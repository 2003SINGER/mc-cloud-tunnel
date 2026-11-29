#!/usr/bin/env python3
"""
mc-cloud-tunnel CLI (macOS & Windows 通用，零第三方依赖)

常用命令:
  python3 tunnel.py init                  # 交互式初始化配置 + 生成网页端可用的 cloud-init.sh
  python3 tunnel.py up                    # 全自动：调云 API 创建按量机器 -> 部署 frps -> 建立本地 MC 穿透
  python3 tunnel.py down                  # 全自动：彻底释放销毁云机器（闲置 0 费用）
  python3 tunnel.py status                # 查看当前是否有未释放的云机器（睡前防忘检查）
  python3 tunnel.py connect <公网IP>       # 半自动：连接你在网页控制台手动创建的云机器
  python3 tunnel.py selftest [公网IP]      # 免装 MC 客户端！一键实测「本地 <-> 云公网IP:25565」双向连通性
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

from mc_tunnel.aliyun import AliyunProvider
from mc_tunnel.deployer import (
    ask_desktop_enable_tunnel,
    copy_to_clipboard,
    ensure_frp_binaries,
    ensure_remote_frps_ready,
    ensure_ssh_keypair,
    generate_cloud_init_script,
    run_end_to_end_ping_test,
    run_local_frpc_foreground,
    send_desktop_alert,
    start_local_frpc_background,
    stop_background_pid,
    wait_tcp_port as wait_frps_already_up,
)
from mc_tunnel.huawei import HuaweiProvider

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
CLOUD_INIT_OUT = ROOT_DIR / "cloud-init.sh"
PRISM_SESSION_PATH = ROOT_DIR / ".prism_session.json"
PRISM_WORKER_PID_PATH = ROOT_DIR / ".prism_worker.pid"
BIN_DIR = ROOT_DIR / ".bin"


DEFAULT_CONFIG: Dict[str, Any] = {
    "provider": "aliyun",
    "frp_port": 7000,
    "frp_token": "",
    "tunnels": [
        {
            "name": "minecraft-java",
            "protocol": "tcp",
            "local_port": 25565,
            "remote_port": 25565,
        },
        {
            "name": "simple-voice-chat-udp",
            "protocol": "udp",
            "local_port": 24454,
            "remote_port": 24454,
        },
    ],
    "aliyun": {
        "access_key_id": "",
        "access_key_secret": "",
        "region_id": "cn-chengdu",
        "spot": False,
        "instance_type": "",
        "traffic_guard": {
            "free_quota_gb": 20.0,
            "warn_at_gb": 15.0,
            "critical_at_gb": 18.0,
            "auto_stop_at_gb": 19.2,
        },
    },
    "huawei": {
        "access_key": "",
        "secret_key": "",
        "region_id": "cn-east-3",
        "spot": False,
        "instance_type": "",
    },
}


def load_or_create_config() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    else:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))

    if not cfg.get("frp_token"):
        cfg["frp_token"] = secrets.token_hex(16)
        save_config(cfg)
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_cloud_init_file(cfg: Dict[str, Any]) -> Path:
    _, pubkey = ensure_ssh_keypair()
    script = generate_cloud_init_script(
        ssh_pubkey=pubkey,
        frp_port=int(cfg.get("frp_port", 7000)),
        auth_token=cfg["frp_token"],
    )
    CLOUD_INIT_OUT.write_text(script, encoding="utf-8", newline="\n")
    return CLOUD_INIT_OUT


def get_required_ports(cfg: Dict[str, Any]) -> List[Tuple[str, int]]:
    ports: List[Tuple[str, int]] = [
        ("tcp", 22),
        ("tcp", int(cfg.get("frp_port", 7000))),
    ]
    for t in cfg.get("tunnels", []):
        proto = t.get("protocol", "tcp").lower()
        rport = int(t["remote_port"])
        if (proto, rport) not in ports:
            ports.append((proto, rport))
    return ports


def get_cloud_provider(cfg: Dict[str, Any]):
    provider_name = cfg.get("provider", "aliyun").lower()
    if provider_name == "aliyun":
        acfg = cfg.get("aliyun", {})
        ak = acfg.get("access_key_id", "").strip()
        sk = acfg.get("access_key_secret", "").strip()
        if not ak or not sk:
            raise RuntimeError(
                "尚未填写阿里云 AccessKey！\n"
                "  - 方式 1（全自动一键买/删机器）：运行 `python3 tunnel.py init` 填入阿里云 AccessKeyId 和 AccessKeySecret。\n"
                "  - 方式 2（手动在阿里云网页测试）：网页创建实例时把本目录 `cloud-init.sh` 粘贴进「自定义数据」，开机后执行 `python3 tunnel.py connect <公网IP>`。"
            )
        return AliyunProvider(ak, sk, acfg.get("region_id", "cn-hangzhou")), acfg
    elif provider_name == "huawei":
        hcfg = cfg.get("huawei", {})
        ak = hcfg.get("access_key", "").strip()
        sk = hcfg.get("secret_key", "").strip()
        if not ak or not sk:
            raise RuntimeError("尚未在 config.json 中填写华为云 access_key / secret_key。")
        return HuaweiProvider(ak, sk, hcfg.get("region_id", "cn-east-3")), hcfg
    else:
        raise RuntimeError(f"不支持的云厂商配置: {provider_name}（可选 aliyun 或 huawei）")


def cmd_init(_args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    print("=== Minecraft 云穿透配置向导 (macOS / Windows 通用) ===")
    print("直接回车可保留括号内的当前值/默认值。\n")

    p_cur = cfg.get("provider", "aliyun")
    p_in = input(f"1. 选择云厂商 [aliyun / huawei] (当前: {p_cur}): ").strip().lower()
    if p_in in ("aliyun", "huawei"):
        cfg["provider"] = p_in

    if cfg["provider"] == "aliyun":
        acfg = cfg.setdefault("aliyun", {})
        reg_cur = acfg.get("region_id", "cn-hangzhou")
        print("\n常用阿里云地域参考: cn-hangzhou(杭州) | cn-shanghai(上海) | cn-shenzhen(深圳) | cn-beijing(北京)")
        reg_in = input(f"2. 阿里云地域 ID (当前: {reg_cur}): ").strip()
        if reg_in:
            acfg["region_id"] = reg_in

        ak_cur = acfg.get("access_key_id", "")
        masked_ak = f"{ak_cur[:6]}..." if len(ak_cur) > 6 else "未设置，留空则使用手动网页建机模式"
        ak_in = input(f"3. 阿里云 AccessKeyId ({masked_ak}): ").strip()
        if ak_in:
            acfg["access_key_id"] = ak_in
        sk_in = input("4. 阿里云 AccessKeySecret (直接回车保持不变): ").strip()
        if sk_in:
            acfg["access_key_secret"] = sk_in

        spot_cur = "y" if acfg.get("spot") else "n"
        spot_in = input(f"5. 是否开启抢占式实例 Spot（价格再降 60%~80%，约 3~5 分钱/小时）[y/N] (当前: {spot_cur}): ").strip().lower()
        if spot_in in ("y", "yes"):
            acfg["spot"] = True
        elif spot_in in ("n", "no"):
            acfg["spot"] = False
    else:
        hcfg = cfg.setdefault("huawei", {})
        reg_cur = hcfg.get("region_id", "cn-east-3")
        print("\n常用华为云区域参考: cn-east-3(上海一) | cn-south-1(广州) | cn-north-4(北京四)")
        reg_in = input(f"2. 华为云区域 ID (当前: {reg_cur}): ").strip()
        if reg_in:
            hcfg["region_id"] = reg_in
        ak_in = input("3. 华为云 Access Key (AK，留空保持不变): ").strip()
        if ak_in:
            hcfg["access_key"] = ak_in
        sk_in = input("4. 华为云 Secret Key (SK，留空保持不变): ").strip()
        if sk_in:
            hcfg["secret_key"] = sk_in

    save_config(cfg)
    ci_path = write_cloud_init_file(cfg)
    print(f"\n[OK] 配置文件已保存: {CONFIG_PATH}")
    print(f"[OK] 开机自动部署脚本已生成: {ci_path}")

    print("\n正在预下载本地 FRP 穿透组件（首次下载后永久缓存）...")
    ensure_frp_binaries(BIN_DIR, need_linux_frps=True)
    print("\n=== 初始化全部完成！ ===")
    print("  - 若已填 AccessKey：运行 `python3 tunnel.py up` 即可全自动买机器+穿透！")
    print("  - 若想手动去阿里云网页开机器测试：复制 `cloud-init.sh` 内容到「自定义数据」，开机后运行 `python3 tunnel.py connect <公网IP>`！")


def cmd_up(args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    write_cloud_init_file(cfg)
    ssh_priv, ssh_pub = ensure_ssh_keypair()

    tunnels = json.loads(json.dumps(cfg["tunnels"]))
    if getattr(args, "local_port", None) and tunnels:
        tunnels[0]["local_port"] = int(args.local_port)

    print("[1/4] 检查本地与云端 FRP 组件缓存...")
    frpc_bin, linux_frps = ensure_frp_binaries(BIN_DIR, need_linux_frps=True)

    provider, pcfg = get_cloud_provider(cfg)
    user_data = CLOUD_INIT_OUT.read_text(encoding="utf-8")
    req_ports = get_required_ports(cfg)

    print(f"[2/4] 正在检查 {cfg['provider']} 云服务器状态...")
    borrowed = False
    inst = None

    finder = getattr(provider, "find_any_running_instances", None)
    if callable(finder):
        running_all = finder()
        managed_running = [x for x in running_all if x.get("managed")]
        external_running = [x for x in running_all if not x.get("managed")]

        if managed_running:
            inst = managed_running[0]
            print(f"  -> 检测到已有专用的穿透云实例 [{inst['region']} | {inst['ip']}]，直接复用！")
        elif external_running:
            cand = external_running[0]
            ans = (
                input(
                    f"\n  [发现已开云电脑] 检测到你当前已开启一台云主机:\n"
                    f"    地域: {cand['region']} | 名称: {cand['name']} | 公网IP: {cand['ip']}\n"
                    f"  是否直接借用这台云电脑联机？（不额外花钱买新机，关穿透时也不会误删它）[Y/n]: "
                )
                .strip()
                .lower()
            )
            if ans in ("", "y", "yes"):
                inst = cand
                borrowed = True
                if not wait_frps_already_up(cand["ip"], int(cfg["frp_port"])):
                    provider.prepare_existing_instance(cand, user_data, req_ports)
                else:
                    # Still ensure MC ports are open in SG
                    provider.prepare_existing_instance(cand, "true", req_ports)

    if inst is None:
        inst = provider.create_instance(
            ssh_pubkey=ssh_pub,
            user_data_script=user_data,
            required_ports=req_ports,
            spot=bool(pcfg.get("spot", False)),
            custom_type=str(pcfg.get("instance_type", "")),
        )

    ip = inst["ip"]
    print(f"  -> 云服务器已就绪！实例 ID: {inst['id']} | 公网 IP: {ip}")

    print("[3/4] 正在确认云端 frps 服务就绪...")
    ensure_remote_frps_ready(
        host=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        ssh_privkey=ssh_priv,
        linux_frps=linux_frps,
    )

    print("[4/4] 正在启动本地 MC 端口映射隧道...")
    t_getter = getattr(provider, "get_monthly_cdt_traffic_gb", None)
    t_guard = pcfg.get("traffic_guard", DEFAULT_CONFIG["aliyun"]["traffic_guard"])
    run_local_frpc_foreground(
        frpc_bin=frpc_bin,
        work_dir=ROOT_DIR,
        server_ip=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        tunnels=tunnels,
        traffic_getter=t_getter,
        traffic_guard=t_guard,
    )

    if borrowed:
        print(
            f"\n[安全保护] {ip} 是你原本自己开启的云电脑（如实验机），已仅关闭本地 MC 穿透，未销毁该云主机！"
        )
    elif not args.keep:
        ans = input("\n是否现在立即释放并销毁云服务器以彻底停止计费？[Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            count = provider.destroy_all()
            print(f"[OK] 已彻底销毁 {count} 台云服务器，当前云端闲置费用为 0 元！")
        else:
            print("[提示] 云服务器仍在运行计费中！稍后不玩时请务必执行 `python3 tunnel.py down` 释放实例。")


def _optional_traffic_hooks(cfg: Dict[str, Any]):
    try:
        provider, pcfg = get_cloud_provider(cfg)
        t_getter = getattr(provider, "get_monthly_cdt_traffic_gb", None)
        t_guard = pcfg.get("traffic_guard", DEFAULT_CONFIG["aliyun"]["traffic_guard"])
        return t_getter, t_guard
    except Exception:
        return None, None


def cmd_connect(args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    write_cloud_init_file(cfg)
    ssh_priv, _ = ensure_ssh_keypair()
    ip = args.host.strip()

    print(f"[1/3] 检查本地 FRP 组件...")
    frpc_bin, linux_frps = ensure_frp_binaries(BIN_DIR, need_linux_frps=True)

    print(f"[2/3] 正在连接手动创建的云服务器 {ip} ...")
    ensure_remote_frps_ready(
        host=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        ssh_privkey=ssh_priv,
        linux_frps=linux_frps,
    )

    print("[3/3] 启动本地 MC 穿透隧道...")
    t_getter, t_guard = _optional_traffic_hooks(cfg)
    run_local_frpc_foreground(
        frpc_bin=frpc_bin,
        work_dir=ROOT_DIR,
        server_ip=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        tunnels=cfg["tunnels"],
        traffic_getter=t_getter,
        traffic_guard=t_guard,
    )


def cmd_selftest(args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    write_cloud_init_file(cfg)
    ssh_priv, ssh_pub = ensure_ssh_keypair()
    frpc_bin, linux_frps = ensure_frp_binaries(BIN_DIR, need_linux_frps=True)

    created_by_test = False
    provider = None

    if args.host:
        ip = args.host.strip()
    else:
        provider, pcfg = get_cloud_provider(cfg)
        existing = provider.list_managed_instances()
        if existing and existing[0]["ip"]:
            ip = existing[0]["ip"]
        else:
            created_by_test = True
            inst = provider.create_instance(
                ssh_pubkey=ssh_pub,
                user_data_script=CLOUD_INIT_OUT.read_text(encoding="utf-8"),
                required_ports=get_required_ports(cfg),
                spot=bool(pcfg.get("spot", False)),
                custom_type=str(pcfg.get("instance_type", "")),
            )
            ip = inst["ip"]

    ensure_remote_frps_ready(
        host=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        ssh_privkey=ssh_priv,
        linux_frps=linux_frps,
    )

    mc_remote_port = int(cfg["tunnels"][0]["remote_port"])
    print(f"  -> 正在无需 MC 客户端的情况下实测公网回环 ({ip}:{mc_remote_port} -> 本地)...")
    ok = run_end_to_end_ping_test(
        frpc_bin=frpc_bin,
        work_dir=ROOT_DIR,
        server_ip=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        remote_port=mc_remote_port,
    )
    if ok:
        print(f"\n[PASS] 穿透全链路自检成功！公网 {ip}:{mc_remote_port} 已成功转发回你的本地电脑！")
    else:
        print(f"\n[FAIL] 自检未收到回包，请确认本地未被占用 {mc_remote_port} 且云安全组已放行 TCP {mc_remote_port}。")

    if created_by_test and provider is not None:
        ans = input("\n自检完成，是否立即释放刚才测试创建的云实例？[Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            provider.destroy_all()
            print("[OK] 测试云实例已释放！")


def cmd_down(_args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    provider, _ = get_cloud_provider(cfg)
    count = provider.destroy_all()
    if count == 0:
        print("[OK] 当前没有任何运行中的 mc-cloud-tunnel 云实例，无需释放（0 计费）。")
    else:
        print(f"[OK] 已成功销毁 {count} 台云实例，停止一切计费！")


def cmd_status(_args: argparse.Namespace) -> None:
    cfg = load_or_create_config()
    provider, pcfg = get_cloud_provider(cfg)
    finder = getattr(provider, "find_any_running_instances", None)
    items = finder() if callable(finder) else provider.list_managed_instances()
    if not items:
        print(f"[{cfg['provider']}] 当前全账号没有运行中的 Linux 云实例（闲置 0 费用）。")
    else:
        print(f"[{cfg['provider']}] 当前共有 {len(items)} 台运行中的云电脑:")
        for i in items:
            tag_label = "本脚本创建" if i.get("managed", True) else "你手动创建的已有云电脑"
            reg_str = f"地域: {i['region']} | " if "region" in i else ""
            print(
                f"  - [{tag_label}] {reg_str}ID: {i['id']} | 公网IP: {i['ip']} | 规格: {i['type']}"
            )

    t_getter = getattr(provider, "get_monthly_cdt_traffic_gb", None)
    if callable(t_getter):
        info = t_getter()
        if info is not None:
            free_q = float(pcfg.get("traffic_guard", {}).get("free_quota_gb", 20.0))
            print(
                f"[流量账单] 本月中国内地公网流量累计已用: {info[0]:.3f} GB / {free_q:.1f} GB "
                f"(剩余免费额度: {max(0.0, free_q - info[0]):.3f} GB)"
            )


def cmd_launch(_args: argparse.Namespace) -> None:
    """双击直接运行的傻瓜交互入口：有 AccessKey 则全自动买机器，没有则直接粘贴公网 IP + 局域网端口即连！"""
    cfg = load_or_create_config()
    write_cloud_init_file(cfg)

    provider_name = cfg.get("provider", "aliyun").lower()
    has_ak = False
    if provider_name == "aliyun":
        acfg = cfg.get("aliyun", {})
        has_ak = bool(acfg.get("access_key_id", "").strip() and acfg.get("access_key_secret", "").strip())
    elif provider_name == "huawei":
        hcfg = cfg.get("huawei", {})
        has_ak = bool(hcfg.get("access_key", "").strip() and hcfg.get("secret_key", "").strip())

    print("=== Minecraft 云穿透一键启动 ===\n")
    lan_in = input("1. 输入 MC「对局域网开放」显示的端口号 (直接按回车默认 25565): ").strip()
    local_mc_port = int(lan_in) if lan_in.isdigit() else 25565

    # Update local_port for main tunnel dynamically (remote_port stays 25565 so cloud security group always matches!)
    tunnels = json.loads(json.dumps(cfg["tunnels"]))
    if tunnels:
        tunnels[0]["local_port"] = local_mc_port

    if has_ak:
        mode = input("2. 直接按回车【自动检测已开云电脑 / 没开则自动买新机】，或输入指定公网IP: ").strip()
        if not mode:
            ns = argparse.Namespace(keep=False, local_port=local_mc_port)
            cmd_up(ns)
            return
        ip = mode
        # If this IP belongs to an existing instance on the user's cloud account, auto-open SG & deploy via Cloud Assistant!
        try:
            provider, _ = get_cloud_provider(cfg)
            finder = getattr(provider, "find_any_running_instances", None)
            if callable(finder):
                matched = [x for x in finder() if x["ip"] == ip]
                if matched and not wait_frps_already_up(ip, int(cfg["frp_port"])):
                    provider.prepare_existing_instance(
                        matched[0],
                        CLOUD_INIT_OUT.read_text(encoding="utf-8"),
                        get_required_ports(cfg),
                    )
        except Exception:
            pass
    else:
        ip = input("2. 请粘贴你在阿里云网页刚创建的实例【公网 IP】: ").strip()
        if not ip:
            print("[提示] 未输入公网 IP，已退出。")
            return

    ssh_priv, _ = ensure_ssh_keypair()
    print("\n[1/3] 准备本地穿透程序（首次运行会自动下载一次，约几秒钟）...")
    frpc_bin, linux_frps = ensure_frp_binaries(BIN_DIR, need_linux_frps=True)

    print(f"[2/3] 正在连接你的阿里云服务器 ({ip})...")
    ensure_remote_frps_ready(
        host=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        ssh_privkey=ssh_priv,
        linux_frps=linux_frps,
    )

    print("[3/3] 正在打通本地 MC 局域网世界与云服务器...")
    t_getter, t_guard = _optional_traffic_hooks(cfg)
    run_local_frpc_foreground(
        frpc_bin=frpc_bin,
        work_dir=ROOT_DIR,
        server_ip=ip,
        frp_port=int(cfg["frp_port"]),
        auth_token=cfg["frp_token"],
        tunnels=tunnels,
        traffic_getter=t_getter,
        traffic_guard=t_guard,
    )


def cmd_prism_start(_args: argparse.Namespace) -> None:
    """
    Prism Launcher 启动前钩子 (Pre-launch command):
    0.05 秒立刻拉起后台 worker 并返回，完全不阻塞 MC 启动！
    游戏启动的同时在后台弹窗询问是否开启云联机（以及并行创建云主机）。
    """
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x08000000
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "prism-worker"], **kwargs)
    PRISM_WORKER_PID_PATH.write_text(str(proc.pid), encoding="utf-8")


def cmd_prism_worker(_args: argparse.Namespace) -> None:
    """
    后台异步执行的 Prism 联机弹窗与云主机部署进程（与 MC 游戏并行运行，0 启动延迟）。
    """
    try:
        if not ask_desktop_enable_tunnel():
            return

        cfg = load_or_create_config()
        write_cloud_init_file(cfg)
        ssh_priv, ssh_pub = ensure_ssh_keypair()
        frpc_bin, linux_frps = ensure_frp_binaries(BIN_DIR, need_linux_frps=True)
        provider, pcfg = get_cloud_provider(cfg)
        user_data = CLOUD_INIT_OUT.read_text(encoding="utf-8")
        req_ports = get_required_ports(cfg)

        # Clean up any leftover background frpc from a crashed session
        if PRISM_SESSION_PATH.exists():
            try:
                old = json.loads(PRISM_SESSION_PATH.read_text(encoding="utf-8"))
                stop_background_pid(int(old.get("frpc_pid", 0)))
            except Exception:
                pass

        borrowed = False
        inst = None
        finder = getattr(provider, "find_any_running_instances", None)
        if callable(finder):
            running_all = finder()
            managed_running = [x for x in running_all if x.get("managed")]
            external_running = [x for x in running_all if not x.get("managed")]
            if managed_running:
                inst = managed_running[0]
            elif external_running:
                inst = external_running[0]
                borrowed = True
                if not wait_frps_already_up(inst["ip"], int(cfg["frp_port"])):
                    provider.prepare_existing_instance(inst, user_data, req_ports)
                else:
                    provider.prepare_existing_instance(inst, "true", req_ports)

        if inst is None:
            send_desktop_alert("MC 云穿透启动中...", "正在自动创建按量云服务器（约 35 秒），游戏随后自动打开。")
            inst = provider.create_instance(
                ssh_pubkey=ssh_pub,
                user_data_script=user_data,
                required_ports=req_ports,
                spot=bool(pcfg.get("spot", False)),
                custom_type=str(pcfg.get("instance_type", "")),
            )

        ip = inst["ip"]
        ensure_remote_frps_ready(
            host=ip,
            frp_port=int(cfg["frp_port"]),
            auth_token=cfg["frp_token"],
            ssh_privkey=ssh_priv,
            linux_frps=linux_frps,
        )

        pid = start_local_frpc_background(
            frpc_bin=frpc_bin,
            work_dir=ROOT_DIR,
            server_ip=ip,
            frp_port=int(cfg["frp_port"]),
            auth_token=cfg["frp_token"],
            tunnels=cfg["tunnels"],
        )

        mc_port = int(cfg["tunnels"][0]["remote_port"]) if cfg["tunnels"] else 25565
        addr = f"{ip}:{mc_port}"
        copied = copy_to_clipboard(addr)

        PRISM_SESSION_PATH.write_text(
            json.dumps(
                {
                    "frpc_pid": pid,
                    "ip": ip,
                    "addr": addr,
                    "borrowed": borrowed,
                    "instance_id": inst["id"],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        mode_str = "已借用现有云电脑" if borrowed else "已自动创建云主机"
        clip_str = "（已自动复制到剪贴板）" if copied else ""
        msg = f"{mode_str}！联机地址 {addr}{clip_str}，进存档点「对局域网开放({mc_port})」即可。"
        print(f"[Prism Pre-launch OK] {msg}")
        send_desktop_alert("MC 联机通道已就绪！", msg)
    except Exception as e:
        print(f"[Prism Pre-launch 警告] {e}", file=sys.stderr)
        send_desktop_alert("MC 云穿透启动失败（仍继续开游戏）", str(e)[:120])


def cmd_prism_stop(_args: argparse.Namespace) -> None:
    """
    Prism Launcher 退出后钩子 (Post-exit command):
    游戏关闭后自动停止后台 worker/frpc；若是脚本自建云主机则自动彻底销毁，若是借用的实验机则保留不动！
    """
    if PRISM_WORKER_PID_PATH.exists():
        try:
            stop_background_pid(int(PRISM_WORKER_PID_PATH.read_text(encoding="utf-8").strip()))
        except Exception:
            pass
        PRISM_WORKER_PID_PATH.unlink(missing_ok=True)

    if not PRISM_SESSION_PATH.exists():
        return
    try:
        sess = json.loads(PRISM_SESSION_PATH.read_text(encoding="utf-8"))
        stop_background_pid(int(sess.get("frpc_pid", 0)))
        borrowed = bool(sess.get("borrowed", True))
        ip = sess.get("ip", "")

        if borrowed:
            msg = f"已关闭本地 MC 穿透；你原本开启的云电脑 ({ip}) 保持运行未受影响。"
            print(f"[Prism Post-exit OK] {msg}")
            send_desktop_alert("MC 联机穿透已关闭", msg)
        else:
            cfg = load_or_create_config()
            provider, _ = get_cloud_provider(cfg)
            count = provider.destroy_all()
            msg = f"游戏已退出，已自动彻底销毁 {count} 台临时云主机，当前 0 计费！"
            print(f"[Prism Post-exit OK] {msg}")
            send_desktop_alert("MC 云主机已自动销毁", msg)
    except Exception as e:
        print(f"[Prism Post-exit 警告] {e}", file=sys.stderr)
        send_desktop_alert("MC 退出清理异常，请手动检查云主机", str(e)[:120])
    finally:
        PRISM_SESSION_PATH.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Minecraft 本地开服 + 阿里云/华为云即开即玩穿透工具")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("launch", help="傻瓜交互模式（双击默认运行）")
    sub.add_parser("init", help="交互式配置云厂商与生成 cloud-init.sh")
    p_up = sub.add_parser("up", help="一键创建云实例并启动本地穿透")
    p_up.add_argument("--keep", action="store_true", help="退出时不询问销毁实例")

    p_conn = sub.add_parser("connect", help="连接手动创建的云服务器公网 IP")
    p_conn.add_argument("host", help="云服务器公网 IP")

    p_test = sub.add_parser("selftest", help="免装 MC 客户端测试公网穿透连通性")
    p_test.add_argument("host", nargs="?", default="", help="可选：手动创建的云服务器公网 IP")

    sub.add_parser("down", help="一键销毁所有本工具创建的云实例")
    sub.add_parser("status", help="查看当前是否有运行中的云实例")
    sub.add_parser("prism-start", help="Prism Launcher 启动前自动钩子（0延迟异步触发）")
    sub.add_parser("prism-worker", help="内部后台联机调度进程")
    sub.add_parser("prism-stop", help="Prism Launcher 退出后自动钩子")

    args = parser.parse_args()
    cmd_name = args.cmd or "launch"

    try:
        {
            "launch": cmd_launch,
            "init": cmd_init,
            "up": cmd_up,
            "connect": cmd_connect,
            "selftest": cmd_selftest,
            "down": cmd_down,
            "status": cmd_status,
            "prism-start": cmd_prism_start,
            "prism-worker": cmd_prism_worker,
            "prism-stop": cmd_prism_stop,
        }[cmd_name](args)
    except KeyboardInterrupt:
        print("\n已取消。")
    except Exception as e:
        print(f"\n[错误] {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
