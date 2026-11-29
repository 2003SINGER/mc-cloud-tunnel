"""Alibaba Cloud (阿里云) ECS + VPC zero-dependency API client."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

COMMON_MAINLAND_REGIONS = [
    "cn-chengdu",
    "cn-beijing",
    "cn-hangzhou",
    "cn-shanghai",
    "cn-shenzhen",
    "cn-guangzhou",
    "cn-wulanchabu",
    "cn-heyuan",
    "cn-qingdao",
    "cn-zhangjiakou",
]
TAG_KEY = "ManagedBy"
TAG_VALUE = "mc-cloud-tunnel"
RESOURCE_NAME = "mc-cloud-tunnel"

PREFERRED_INSTANCE_TYPES = [
    "ecs.e-c1m1.large",    # 首选：经济型 e 2C2G (~0.094元/时)
    "ecs.e-c1m2.large",    # 次选：经济型 e 2C4G
    "ecs.t6-c2m1.large",   # 备选：突发性能 2C1G
    "ecs.t6-c1m1.large",   # 备选：突发性能 2C2G
    "ecs.u1-c1m1.large",   # 通用算力 2C2G
    "ecs.s6-c1m1.small",   # 1C1G
    "ecs.s6-c1m2.small",   # 1C2G
    "ecs.n4.small",        # 1C2G
]

PREFERRED_DISK_CATEGORIES = [
    "cloud_essd_entry",
    "cloud_efficiency",
    "cloud_auto",
    "cloud_essd",
    "cloud_ssd",
]


def _percent_encode(val: Any) -> str:
    return urllib.parse.quote(str(val), safe="-_.~")


class AliyunProvider:
    def __init__(self, access_key_id: str, access_key_secret: str, region_id: str) -> None:
        self.ak = access_key_id.strip()
        self.sk = access_key_secret.strip()
        self.region_id = region_id.strip()
        self._ecs_endpoint: Optional[str] = None
        self._vpc_endpoint: str = "vpc.aliyuncs.com"

    def _rpc_request(
        self,
        endpoint: str,
        version: str,
        action: str,
        params: Dict[str, Any],
        timeout: int = 30,
    ) -> Dict[str, Any]:
        all_params: Dict[str, str] = {
            "Format": "JSON",
            "Version": version,
            "AccessKeyId": self.ak,
            "SignatureMethod": "HMAC-SHA1",
            "Timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "SignatureVersion": "1.0",
            "SignatureNonce": uuid.uuid4().hex,
            "Action": action,
        }
        for k, v in params.items():
            if v is not None:
                all_params[k] = str(v)

        canonical_qs = "&".join(
            f"{_percent_encode(k)}={_percent_encode(v)}"
            for k, v in sorted(all_params.items())
        )
        string_to_sign = f"POST&%2F&{_percent_encode(canonical_qs)}"
        digest = hmac.new(
            (self.sk + "&").encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        all_params["Signature"] = base64.b64encode(digest).decode("utf-8")

        body = urllib.parse.urlencode(all_params).encode("utf-8")
        req = urllib.request.Request(
            f"https://{endpoint}/",
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_text)
                code = err_json.get("Code", "")
                msg = err_json.get("Message", err_text)
            except json.JSONDecodeError:
                code, msg = str(e.code), err_text
            hint = ""
            if "NotEnoughBalance" in code or "100" in msg:
                hint = (
                    "\n  [提示] 阿里云开通按量付费 ECS 通常要求账户现金余额 ≥ 100 元作为门槛押金。"
                    "\n         实际扣费会优先抵扣你的代金券（现金不会花掉，随时可提现）。"
                )
            elif "InvalidAccessKeyId" in code or "SignatureDoesNotMatch" in code:
                hint = "\n  [提示] 请检查 config.json 中的阿里云 AccessKeyId 和 AccessKeySecret 是否正确。"
            raise RuntimeError(f"阿里云 API 错误 [{action}] {code}: {msg}{hint}") from e

    def _get_ecs_endpoint(self) -> str:
        if self._ecs_endpoint:
            return self._ecs_endpoint
        data = self._rpc_request("ecs.aliyuncs.com", "2014-05-26", "DescribeRegions", {})
        for r in data.get("Regions", {}).get("Region", []):
            if r.get("RegionId") == self.region_id:
                self._ecs_endpoint = r.get("RegionEndpoint", "ecs.aliyuncs.com")
                return self._ecs_endpoint
        self._ecs_endpoint = f"ecs.{self.region_id}.aliyuncs.com"
        return self._ecs_endpoint

    def ecs(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        ep = self._get_ecs_endpoint()
        p = {"RegionId": self.region_id, **params}
        return self._rpc_request(ep, "2014-05-26", action, p)

    def vpc(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        p = {"RegionId": self.region_id, **params}
        return self._rpc_request(self._vpc_endpoint, "2016-04-28", action, p)

    def list_managed_instances(self) -> List[Dict[str, Any]]:
        data = self.ecs(
            "DescribeInstances",
            {
                "Tag.1.Key": TAG_KEY,
                "Tag.1.Value": TAG_VALUE,
                "PageSize": 50,
            },
        )
        items = data.get("Instances", {}).get("Instance", [])
        result = []
        for inst in items:
            pub_ips = inst.get("PublicIpAddress", {}).get("IpAddress", [])
            eip = inst.get("EipAddress", {}).get("IpAddress", "")
            ip = pub_ips[0] if pub_ips else eip
            result.append(
                {
                    "id": inst["InstanceId"],
                    "name": inst.get("InstanceName", ""),
                    "status": inst.get("Status", ""),
                    "ip": ip,
                    "type": inst.get("InstanceType", ""),
                    "zone": inst.get("ZoneId", ""),
                }
            )
        return result

    def _select_zone_type_disk(
        self, spot: bool, custom_type: str = ""
    ) -> Tuple[str, str, str]:
        spot_strategy = "SpotAsPriceGo" if spot else "NoSpot"
        res = self.ecs(
            "DescribeAvailableResource",
            {
                "DestinationResource": "InstanceType",
                "InstanceChargeType": "PostPaid",
                "IoOptimized": "optimized",
                "SpotStrategy": spot_strategy,
            },
        )
        zones = res.get("AvailableZones", {}).get("AvailableZone", [])
        # Map: instance_type -> list of zones
        type_to_zones: Dict[str, List[str]] = {}
        for z in zones:
            if z.get("Status") != "Available":
                continue
            zid = z["ZoneId"]
            for ar in z.get("AvailableResources", {}).get("AvailableResource", []):
                for sr in ar.get("SupportedResources", {}).get("SupportedResource", []):
                    if sr.get("Status") == "Available" and sr.get("StatusCategory") in (
                        "WithStock",
                        "ClosedWithStock",
                        None,
                        "",
                    ):
                        itype = sr["Value"]
                        type_to_zones.setdefault(itype, []).append(zid)

        candidates = [custom_type] if custom_type else PREFERRED_INSTANCE_TYPES
        chosen_type = ""
        for c in candidates:
            if c and c in type_to_zones:
                chosen_type = c
                break

        if not chosen_type:
            # Fallback to any available small/large entry-level x86 type
            for itype in sorted(type_to_zones.keys()):
                if any(
                    itype.startswith(p)
                    for p in ("ecs.e-", "ecs.t6-", "ecs.u1-", "ecs.s6-", "ecs.c")
                ) and itype.endswith((".small", ".large")):
                    chosen_type = itype
                    break

        if not chosen_type:
            raise RuntimeError(
                f"当前地域 ({self.region_id}) 未找到有库存的低配按量实例规格，请在 config.json 换个地域（如 cn-hangzhou / cn-shenzhen / cn-beijing）。"
            )

        # Query disk support across all candidate zones so we always pick the cheapest disk (e.g. cloud_essd_entry)!
        zone_disks: Dict[str, set] = {}
        for zid in type_to_zones[chosen_type]:
            dres = self.ecs(
                "DescribeAvailableResource",
                {
                    "DestinationResource": "SystemDisk",
                    "ZoneId": zid,
                    "InstanceType": chosen_type,
                    "InstanceChargeType": "PostPaid",
                },
            )
            avail_disks = set()
            for z in dres.get("AvailableZones", {}).get("AvailableZone", []):
                for ar in z.get("AvailableResources", {}).get("AvailableResource", []):
                    for sr in ar.get("SupportedResources", {}).get("SupportedResource", []):
                        if sr.get("Status") == "Available":
                            avail_disks.add(sr["Value"])
            zone_disks[zid] = avail_disks

        for dc in PREFERRED_DISK_CATEGORIES:
            for zid in type_to_zones[chosen_type]:
                if dc in zone_disks.get(zid, set()):
                    return zid, chosen_type, dc

        raise RuntimeError(f"规格 {chosen_type} 未找到匹配的系统盘库存，请稍后重试或更换地域。")

    def _select_ubuntu_image(self, instance_type: str) -> Tuple[str, int]:
        res = self.ecs(
            "DescribeImages",
            {
                "ImageOwnerAlias": "system",
                "OSType": "linux",
                "Architecture": "x86_64",
                "InstanceType": instance_type,
                "Status": "Available",
                "ActionType": "CreateEcs",
                "PageSize": 100,
            },
        )
        images = res.get("Images", {}).get("Image", [])
        for prefix in ("ubuntu_24_04", "ubuntu_22_04", "debian_12", "aliyun_3"):
            for img in images:
                if img.get("ImageId", "").startswith(prefix):
                    return img["ImageId"], max(20, int(img.get("Size", 20)))
        if images:
            return images[0]["ImageId"], max(20, int(images[0].get("Size", 20)))
        raise RuntimeError("未找到可用的 Linux 系统镜像。")

    def _ensure_network_and_sg(
        self, zone_id: str, required_ports: List[Tuple[str, int]]
    ) -> Tuple[str, str]:
        # 1. VPC
        vpcs = self.vpc("DescribeVpcs", {"VpcName": RESOURCE_NAME}).get("Vpcs", {}).get("Vpc", [])
        if vpcs:
            vpc_id = vpcs[0]["VpcId"]
        else:
            print("  -> 正在首次自动创建专属 VPC 网络...")
            vpc_id = self.vpc(
                "CreateVpc",
                {"VpcName": RESOURCE_NAME, "CidrBlock": "172.16.0.0/12"},
            )["VpcId"]

        # Wait VPC Available
        for _ in range(20):
            v = self.vpc("DescribeVpcs", {"VpcId": vpc_id}).get("Vpcs", {}).get("Vpc", [])
            if v and v[0].get("Status") == "Available":
                break
            time.sleep(2)

        # 2. VSwitch in target zone
        vsws = (
            self.vpc("DescribeVSwitches", {"VpcId": vpc_id, "ZoneId": zone_id})
            .get("VSwitches", {})
            .get("VSwitch", [])
        )
        if vsws:
            vsw_id = vsws[0]["VSwitchId"]
        else:
            all_vsws = (
                self.vpc("DescribeVSwitches", {"VpcId": vpc_id})
                .get("VSwitches", {})
                .get("VSwitch", [])
            )
            used_octets = set()
            for s in all_vsws:
                parts = s.get("CidrBlock", "").split(".")
                if len(parts) == 4 and parts[0] == "172":
                    used_octets.add(int(parts[2]))
            octet = next(i for i in range(1, 250) if i not in used_octets)
            cidr = f"172.16.{octet}.0/24"
            print(f"  -> 正在可用区 {zone_id} 创建交换机 ({cidr})...")
            vsw_id = self.vpc(
                "CreateVSwitch",
                {
                    "VpcId": vpc_id,
                    "ZoneId": zone_id,
                    "CidrBlock": cidr,
                    "VSwitchName": f"{RESOURCE_NAME}-{zone_id}",
                },
            )["VSwitchId"]
            for _ in range(15):
                sv = (
                    self.vpc("DescribeVSwitches", {"VSwitchId": vsw_id})
                    .get("VSwitches", {})
                    .get("VSwitch", [])
                )
                if sv and sv[0].get("Status") == "Available":
                    break
                time.sleep(1.5)

        # 3. Security Group
        sgs = (
            self.ecs("DescribeSecurityGroups", {"VpcId": vpc_id, "SecurityGroupName": RESOURCE_NAME})
            .get("SecurityGroups", {})
            .get("SecurityGroup", [])
        )
        if sgs:
            sg_id = sgs[0]["SecurityGroupId"]
        else:
            print("  -> 正在创建安全组并放行 MC 与穿透端口...")
            sg_id = self.ecs(
                "CreateSecurityGroup",
                {
                    "VpcId": vpc_id,
                    "SecurityGroupName": RESOURCE_NAME,
                    "Description": "Managed by mc-cloud-tunnel",
                },
            )["SecurityGroupId"]

        # Ensure all required ports are open
        existing_perms = (
            self.ecs("DescribeSecurityGroupAttribute", {"SecurityGroupId": sg_id})
            .get("Permissions", {})
            .get("Permission", [])
        )
        existing_set = {
            (p.get("IpProtocol", "").lower(), p.get("PortRange", ""))
            for p in existing_perms
            if p.get("Direction") in ("ingress", None, "")
        }
        for proto, port in required_ports:
            pr = f"{port}/{port}"
            if (proto.lower(), pr) not in existing_set:
                self.ecs(
                    "AuthorizeSecurityGroup",
                    {
                        "SecurityGroupId": sg_id,
                        "IpProtocol": proto.lower(),
                        "PortRange": pr,
                        "SourceCidrIp": "0.0.0.0/0",
                        "Policy": "accept",
                    },
                )

        return vsw_id, sg_id

    def create_instance(
        self,
        ssh_pubkey: str,
        user_data_script: str,
        required_ports: List[Tuple[str, int]],
        spot: bool = False,
        custom_type: str = "",
    ) -> Dict[str, Any]:
        existing = [
            i for i in self.list_managed_instances() if i["status"] not in ("Stopping", "Stopped")
        ]
        if existing and existing[0]["ip"]:
            print(f"  -> 检测到已有运行中的云穿透实例: {existing[0]['id']} ({existing[0]['ip']})，直接复用！")
            return existing[0]

        zone_id, instance_type, disk_cat = self._select_zone_type_disk(spot=spot, custom_type=custom_type)
        image_id, disk_size = self._select_ubuntu_image(instance_type)
        print(
            f"  -> 已自动匹配最低价库存规格: {instance_type} | 可用区: {zone_id} | 磁盘: {disk_cat} ({disk_size}G) | 镜像: {image_id}"
        )

        vsw_id, sg_id = self._ensure_network_and_sg(zone_id, required_ports)
        b64_userdata = base64.b64encode(user_data_script.encode("utf-8")).decode("utf-8")

        params: Dict[str, Any] = {
            "ZoneId": zone_id,
            "ImageId": image_id,
            "InstanceType": instance_type,
            "SecurityGroupId": sg_id,
            "VSwitchId": vsw_id,
            "InstanceName": RESOURCE_NAME,
            "HostName": "mc-tunnel",
            "InstanceChargeType": "PostPaid",
            "SpotStrategy": "SpotAsPriceGo" if spot else "NoSpot",
            "InternetChargeType": "PayByTraffic",
            "InternetMaxBandwidthOut": 100,
            "SystemDisk.Category": disk_cat,
            "SystemDisk.Size": disk_size,
            "UserData": b64_userdata,
            "Amount": 1,
            "Tag.1.Key": TAG_KEY,
            "Tag.1.Value": TAG_VALUE,
        }
        print("  -> 正在调用阿里云 RunInstances 创建实例（100Mbps 峰值按流量计费）...")
        res = self.ecs("RunInstances", params)
        inst_ids = res.get("InstanceIdSets", {}).get("InstanceIdSet", [])
        if not inst_ids:
            raise RuntimeError(f"创建实例未返回 InstanceId: {res}")
        inst_id = inst_ids[0]
        print(f"  -> 实例已创建: {inst_id}，等待分配公网 IP 并启动系统...")

        for _ in range(45):
            time.sleep(3)
            items = self.list_managed_instances()
            for item in items:
                if item["id"] == inst_id and item["ip"] and item["status"] == "Running":
                    return item
        raise RuntimeError(f"等待实例 {inst_id} 启动超时，请执行 status 查看状态。")

    def find_any_running_instances(self) -> List[Dict[str, Any]]:
        """Scan configured region + common regions in parallel for ANY running Linux ECS with public IP."""
        regions = [self.region_id] + [r for r in COMMON_MAINLAND_REGIONS if r != self.region_id]

        def _scan_one(reg: str) -> List[Dict[str, Any]]:
            try:
                p = AliyunProvider(self.ak, self.sk, reg)
                data = p.ecs("DescribeInstances", {"Status": "Running", "PageSize": 20})
                found = []
                for inst in data.get("Instances", {}).get("Instance", []):
                    if str(inst.get("OSType", "linux")).lower() != "linux":
                        continue
                    pub_ips = inst.get("PublicIpAddress", {}).get("IpAddress", [])
                    eip = inst.get("EipAddress", {}).get("IpAddress", "")
                    ip = pub_ips[0] if pub_ips else eip
                    if not ip:
                        continue
                    tags = inst.get("Tags", {}).get("Tag", [])
                    is_managed = any(
                        t.get("TagKey") == TAG_KEY and t.get("TagValue") == TAG_VALUE for t in tags
                    )
                    sgs = inst.get("SecurityGroupIds", {}).get("SecurityGroupId", [])
                    found.append(
                        {
                            "id": inst["InstanceId"],
                            "name": inst.get("InstanceName", ""),
                            "status": inst.get("Status", ""),
                            "ip": ip,
                            "type": inst.get("InstanceType", ""),
                            "zone": inst.get("ZoneId", ""),
                            "region": reg,
                            "sg_ids": sgs,
                            "managed": is_managed,
                        }
                    )
                return found
            except Exception:
                return []

        results: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for chunk in pool.map(_scan_one, regions):
                results.extend(chunk)
        return results

    def prepare_existing_instance(
        self,
        inst: Dict[str, Any],
        setup_script: str,
        required_ports: List[Tuple[str, int]],
    ) -> None:
        """
        Ensure required ports are allowed on the existing instance's Security Group,
        and deploy/start frps via Alibaba Cloud Assistant (RunCommand) with zero SSH needed!
        """
        reg = inst.get("region") or self.region_id
        p = AliyunProvider(self.ak, self.sk, reg)
        sg_ids = inst.get("sg_ids", [])
        if sg_ids:
            sg_id = sg_ids[0]
            existing_perms = (
                p.ecs("DescribeSecurityGroupAttribute", {"SecurityGroupId": sg_id})
                .get("Permissions", {})
                .get("Permission", [])
            )
            existing_set = {
                (perm.get("IpProtocol", "").lower(), perm.get("PortRange", ""))
                for perm in existing_perms
                if perm.get("Direction") in ("ingress", None, "")
            }
            for proto, port in required_ports:
                pr = f"{port}/{port}"
                if (proto.lower(), pr) not in existing_set:
                    print(f"  -> 正在为已有云电脑安全组 ({sg_id}) 自动放行端口 {proto.upper()} {port}...")
                    p.ecs(
                        "AuthorizeSecurityGroup",
                        {
                            "SecurityGroupId": sg_id,
                            "IpProtocol": proto.lower(),
                            "PortRange": pr,
                            "SourceCidrIp": "0.0.0.0/0",
                            "Policy": "accept",
                            "Description": "mc-cloud-tunnel",
                        },
                    )

        print(f"  -> 正在通过阿里云「云助手」免密向 {inst['id']} ({inst['ip']}) 部署启动穿透服务...")
        b64_cmd = base64.b64encode(setup_script.encode("utf-8")).decode("utf-8")
        p.ecs(
            "RunCommand",
            {
                "Type": "RunShellScript",
                "CommandContent": b64_cmd,
                "ContentEncoding": "Base64",
                "Timeout": 120,
                "InstanceId.1": inst["id"],
            },
        )

    def get_monthly_cdt_traffic_gb(self) -> Optional[Tuple[float, float]]:
        """
        Query Alibaba Cloud CDT API for current calendar month Mainland China internet traffic.
        Returns (mainland_used_gb, non_mainland_used_gb) in GiB (1024^3), or None if unavailable.
        """
        try:
            res = self._rpc_request("cdt.aliyuncs.com", "2021-08-13", "ListCdtInternetTraffic", {})
            mainland_bytes = 0
            global_bytes = 0
            for item in res.get("TrafficDetails", []):
                b = int(item.get("Traffic", 0))
                reg = str(item.get("BusinessRegionId", ""))
                if reg.startswith("cn-") and reg != "cn-hongkong":
                    mainland_bytes += b
                else:
                    global_bytes += b
            gib = float(1024 ** 3)
            return mainland_bytes / gib, global_bytes / gib
        except Exception:
            return None

    def destroy_all(self) -> int:
        items = self.list_managed_instances()
        if not items:
            return 0
        params: Dict[str, Any] = {"Force": "true"}
        for idx, item in enumerate(items, start=1):
            params[f"InstanceId.{idx}"] = item["id"]
            print(f"  -> 正在彻底释放阿里云实例: {item['id']} ({item['ip'] or '无IP'})...")
        self.ecs("DeleteInstances", params)
        return len(items)
