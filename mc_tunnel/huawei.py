"""Huawei Cloud (华为云) IAM + VPC + IMS + ECS zero-dependency API client."""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

TAG_KEY = "ManagedBy"
TAG_VALUE = "mc-cloud-tunnel"
RESOURCE_NAME = "mc-cloud-tunnel"

PREFERRED_FLAVORS = [
    "t6.small.1",    # 通用入门型 1C1G (~0.044元/时)
    "t6.medium.2",   # 通用入门型 1C2G (~0.084元/时)
    "t6.large.1",    # 通用入门型 2C2G (~0.10元/时)
    "s6.small.1",    # 通用计算型 1C1G
    "s7n.small.1",   # 1C1G
    "x1.1u.1g",      # 柔性算力 1C1G
    "x1.1u.2g",      # 柔性算力 1C2G
    "s6.medium.2",   # 1C2G
    "c7n.small.1",
    "c6.small.1",
]


def _hw_quote(s: str) -> str:
    return urllib.parse.quote(s, safe="~")


def _canonical_uri(path: str) -> str:
    if not path:
        return "/"
    parts = urllib.parse.unquote(path).split("/")
    encoded = "/".join(_hw_quote(p) for p in parts)
    if not encoded.endswith("/"):
        encoded += "/"
    return encoded


def _canonical_query(query: str) -> str:
    if not query:
        return ""
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    encoded_pairs = sorted((_hw_quote(k), _hw_quote(v)) for k, v in pairs)
    return "&".join(f"{k}={v}" for k, v in encoded_pairs)


class HuaweiProvider:
    def __init__(self, access_key: str, secret_key: str, region_id: str) -> None:
        self.ak = access_key.strip()
        self.sk = secret_key.strip()
        self.region_id = region_id.strip()
        self._project_id: Optional[str] = None

    def _request(
        self,
        method: str,
        url: str,
        body_obj: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> Dict[str, Any]:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.netloc
        sdk_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        body_bytes = b""
        headers: Dict[str, str] = {
            "Host": host,
            "X-Sdk-Date": sdk_date,
        }
        if body_obj is not None:
            body_bytes = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        lower_headers = sorted((k.lower(), v.strip()) for k, v in headers.items())
        canonical_headers = "".join(f"{k}:{v}\n" for k, v in lower_headers)
        signed_headers = ";".join(k for k, _ in lower_headers)
        hashed_payload = hashlib.sha256(body_bytes).hexdigest()

        canonical_req = "\n".join(
            [
                method.upper(),
                _canonical_uri(parsed.path),
                _canonical_query(parsed.query),
                canonical_headers,
                signed_headers,
                hashed_payload,
            ]
        )
        string_to_sign = "\n".join(
            [
                "SDK-HMAC-SHA256",
                sdk_date,
                hashlib.sha256(canonical_req.encode("utf-8")).hexdigest(),
            ]
        )
        signature = hmac.new(
            self.sk.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        headers["Authorization"] = (
            f"SDK-HMAC-SHA256 Access={self.ak}, SignedHeaders={signed_headers}, Signature={signature}"
        )

        req = urllib.request.Request(
            url,
            data=body_bytes if method.upper() in ("POST", "PUT", "PATCH", "DELETE") and body_bytes else None,
            method=method.upper(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", errors="replace")
            hint = ""
            if "balance" in err_text.lower() or "enough" in err_text.lower() or "Ecs.0005" in err_text:
                hint = "\n  [提示] 华为云按需计费若提示余额不足，请确认代金券适用范围（通用/ECS按需）或账户门槛余额。"
            raise RuntimeError(f"华为云 API 错误 [{method} {url}] HTTP {e.code}: {err_text}{hint}") from e

    def _get_project_id(self) -> str:
        if self._project_id:
            return self._project_id
        url = f"https://iam.myhuaweicloud.com/v3/projects?name={urllib.parse.quote(self.region_id)}"
        data = self._request("GET", url)
        projects = data.get("projects", [])
        if not projects:
            raise RuntimeError(
                f"未找到华为云区域 {self.region_id} 对应的 project_id，请确认区域名称（如 cn-east-3 / cn-north-4 / cn-south-1）。"
            )
        self._project_id = projects[0]["id"]
        return self._project_id

    def list_managed_instances(self) -> List[Dict[str, Any]]:
        pid = self._get_project_id()
        url = f"https://ecs.{self.region_id}.myhuaweicloud.com/v1/{pid}/cloudservers/detail?name={RESOURCE_NAME}"
        data = self._request("GET", url)
        result = []
        for srv in data.get("servers", []):
            status = srv.get("status", "")
            if status in ("DELETED", "SOFT_DELETED"):
                continue
            tags = srv.get("tags", [])
            # Huawei tags format in detail is ["ManagedBy=mc-cloud-tunnel"] or srv name exact match
            if f"{TAG_KEY}={TAG_VALUE}" not in tags and srv.get("name") != RESOURCE_NAME:
                continue
            pub_ip = ""
            for _, addrs in srv.get("addresses", {}).items():
                for a in addrs:
                    if a.get("OS-EXT-IPS:type") == "floating":
                        pub_ip = a.get("addr", "")
                        break
            result.append(
                {
                    "id": srv["id"],
                    "name": srv.get("name", ""),
                    "status": status,
                    "ip": pub_ip,
                    "type": srv.get("flavor", {}).get("id", ""),
                    "zone": srv.get("OS-EXT-AZ:availability_zone", ""),
                }
            )
        return result

    def _select_flavor_and_az(self, custom_type: str = "") -> Tuple[str, str]:
        pid = self._get_project_id()
        url = f"https://ecs.{self.region_id}.myhuaweicloud.com/v1/{pid}/cloudservers/flavors"
        data = self._request("GET", url)
        flavors = data.get("flavors", [])

        flavor_map: Dict[str, str] = {}
        for f in flavors:
            fid = f.get("id", "")
            specs = f.get("os_extra_specs", {})
            arch = specs.get("ecs:instance_architecture", "x86_64")
            if arch and "arm" in arch.lower():
                continue
            az_status = specs.get("cond:operation:az", "")
            # Parse e.g. "cn-east-3a(normal),cn-east-3b(sellout)"
            normal_azs = re.findall(r"([a-z0-9-]+)\(normal\)", az_status)
            op_status = specs.get("cond:operation:status", "normal")
            if normal_azs:
                flavor_map[fid] = normal_azs[0]
            elif op_status in ("normal", "promotion", ""):
                flavor_map[fid] = ""

        candidates = [custom_type] if custom_type else PREFERRED_FLAVORS
        for c in candidates:
            if c and c in flavor_map:
                return c, flavor_map[c]

        # Fallback: pick smallest vcpus/ram x86 flavor with normal AZ
        valid = []
        for f in flavors:
            fid = f.get("id", "")
            if fid in flavor_map and int(f.get("vcpus", 99)) <= 2 and int(f.get("ram", 99999)) <= 4096:
                valid.append((int(f.get("vcpus", 99)), int(f.get("ram", 99999)), fid))
        if valid:
            valid.sort()
            chosen = valid[0][2]
            return chosen, flavor_map[chosen]

        raise RuntimeError(f"华为云区域 {self.region_id} 未找到可用的低配 x86 实例规格。")

    def _select_ubuntu_image(self) -> str:
        url = (
            f"https://ims.{self.region_id}.myhuaweicloud.com/v2/cloudimages"
            "?__imagetype=gold&__os_type=Linux&__os_bit=64&status=active&limit=100"
        )
        data = self._request("GET", url)
        images = [
            img
            for img in data.get("images", [])
            if img.get("__support_arm") != "true"
        ]
        for keyword in ("Ubuntu 24.04", "Ubuntu 22.04", "Debian 12"):
            for img in images:
                if keyword.lower() in img.get("name", "").lower() and "arm" not in img.get("name", "").lower():
                    return img["id"]
        if images:
            return images[0]["id"]
        raise RuntimeError("未找到可用的华为云公共 Linux 镜像。")

    def _ensure_network_and_sg(self, required_ports: List[Tuple[str, int]]) -> Tuple[str, str, str]:
        pid = self._get_project_id()
        vpc_base = f"https://vpc.{self.region_id}.myhuaweicloud.com/v1/{pid}"

        # 1. VPC
        vpcs = [
            v
            for v in self._request("GET", f"{vpc_base}/vpcs").get("vpcs", [])
            if v.get("name") == RESOURCE_NAME
        ]
        if vpcs:
            vpc_id = vpcs[0]["id"]
        else:
            print("  -> 正在首次自动创建华为云专属 VPC...")
            vpc_id = self._request(
                "POST",
                f"{vpc_base}/vpcs",
                {"vpc": {"name": RESOURCE_NAME, "cidr": "192.168.0.0/16"}},
            )["vpc"]["id"]

        # 2. Subnet
        subs = self._request("GET", f"{vpc_base}/subnets?vpc_id={vpc_id}").get("subnets", [])
        if subs:
            subnet_id = subs[0]["id"]
        else:
            print("  -> 正在创建子网...")
            subnet_id = self._request(
                "POST",
                f"{vpc_base}/subnets",
                {
                    "subnet": {
                        "name": f"{RESOURCE_NAME}-sub",
                        "cidr": "192.168.1.0/24",
                        "gateway_ip": "192.168.1.1",
                        "vpc_id": vpc_id,
                        "dnsList": ["100.125.1.250", "223.5.5.5"],
                    }
                },
            )["subnet"]["id"]
            for _ in range(15):
                s = self._request("GET", f"{vpc_base}/subnets/{subnet_id}").get("subnet", {})
                if s.get("status") == "ACTIVE":
                    break
                time.sleep(2)

        # 3. Security Group
        sgs = [
            g
            for g in self._request("GET", f"{vpc_base}/security-groups").get("security_groups", [])
            if g.get("name") == RESOURCE_NAME
        ]
        if sgs:
            sg = sgs[0]
            sg_id = sg["id"]
        else:
            print("  -> 正在创建华为云安全组并放行端口...")
            sg = self._request(
                "POST",
                f"{vpc_base}/security-groups",
                {"security_group": {"name": RESOURCE_NAME}},
            )["security_group"]
            sg_id = sg["id"]

        sg_detail = self._request("GET", f"{vpc_base}/security-groups/{sg_id}").get("security_group", {})
        existing_rules = set()
        for r in sg_detail.get("security_group_rules", []):
            if r.get("direction") == "ingress" and r.get("ethertype") == "IPv4":
                existing_rules.add(
                    (
                        (r.get("protocol") or "").lower(),
                        r.get("port_range_min"),
                        r.get("port_range_max"),
                    )
                )

        for proto, port in required_ports:
            if (proto.lower(), port, port) not in existing_rules:
                self._request(
                    "POST",
                    f"{vpc_base}/security-group-rules",
                    {
                        "security_group_rule": {
                            "security_group_id": sg_id,
                            "direction": "ingress",
                            "ethertype": "IPv4",
                            "protocol": proto.lower(),
                            "port_range_min": port,
                            "port_range_max": port,
                            "remote_ip_prefix": "0.0.0.0/0",
                        }
                    },
                )

        return vpc_id, subnet_id, sg_id

    def create_instance(
        self,
        ssh_pubkey: str,
        user_data_script: str,
        required_ports: List[Tuple[str, int]],
        spot: bool = False,
        custom_type: str = "",
    ) -> Dict[str, Any]:
        existing = [i for i in self.list_managed_instances() if i["status"] == "ACTIVE" and i["ip"]]
        if existing:
            print(f"  -> 检测到已有运行中的华为云实例: {existing[0]['id']} ({existing[0]['ip']})，直接复用！")
            return existing[0]

        pid = self._get_project_id()
        flavor_id, az = self._select_flavor_and_az(custom_type=custom_type)
        image_id = self._select_ubuntu_image()
        print(f"  -> 已自动匹配最低价华为云规格: {flavor_id} | 可用区: {az or '自动'} | 镜像: {image_id}")

        vpc_id, subnet_id, sg_id = self._ensure_network_and_sg(required_ports)
        b64_userdata = base64.b64encode(user_data_script.encode("utf-8")).decode("utf-8")

        ecs_url = f"https://ecs.{self.region_id}.myhuaweicloud.com/v1/{pid}/cloudservers"
        last_err = None
        for vol_type in ("GPSSD", "SAS", "SSD"):
            server_payload: Dict[str, Any] = {
                "name": RESOURCE_NAME,
                "imageRef": image_id,
                "flavorRef": flavor_id,
                "vpcid": vpc_id,
                "nics": [{"subnet_id": subnet_id}],
                "security_groups": [{"id": sg_id}],
                "root_volume": {"volumetype": vol_type, "size": 40},
                "publicip": {
                    "eip": {
                        "iptype": "5_bgp",
                        "bandwidth": {
                            "size": 100,
                            "sharetype": "PER",
                            "chargemode": "traffic",
                        },
                    }
                },
                "user_data": b64_userdata,
                "server_tags": [{"key": TAG_KEY, "value": TAG_VALUE}],
                "extendparam": {"chargingMode": 0},
            }
            if az:
                server_payload["availability_zone"] = az
            if spot:
                server_payload["extendparam"]["marketType"] = "spot"

            try:
                print(f"  -> 正在创建华为云按需实例（100Mbps 按流量 EIP，磁盘 {vol_type}）...")
                res = self._request("POST", ecs_url, {"server": server_payload})
                server_ids = res.get("serverIds", [])
                break
            except RuntimeError as err:
                last_err = err
                if "volumetype" in str(err).lower() or "disk" in str(err).lower() or "Ecs.01" in str(err):
                    continue
                raise
        else:
            raise last_err or RuntimeError("创建华为云实例失败。")

        print("  -> 创建请求已提交，等待华为云分配弹性公网 IP 并启动系统...")
        for _ in range(50):
            time.sleep(3)
            items = self.list_managed_instances()
            for item in items:
                if (not server_ids or item["id"] in server_ids) and item["ip"] and item["status"] == "ACTIVE":
                    return item
        raise RuntimeError("等待华为云实例启动超时，请运行 status 查看状态。")

    def destroy_all(self) -> int:
        items = self.list_managed_instances()
        if not items:
            return 0
        pid = self._get_project_id()
        url = f"https://ecs.{self.region_id}.myhuaweicloud.com/v1/{pid}/cloudservers/delete"
        for item in items:
            print(f"  -> 正在彻底删除华为云实例及弹性公网IP/云硬盘: {item['id']} ({item['ip'] or '无IP'})...")
        self._request(
            "POST",
            url,
            {
                "servers": [{"id": i["id"]} for i in items],
                "delete_publicip": True,
                "delete_volume": True,
            },
        )
        return len(items)
