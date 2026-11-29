"""FRP binary downloader, Cloud-Init generator, SSH/SCP deployer, and local tunnel runner."""

from __future__ import annotations

import io
import os
import platform
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FRP_VERSION = "0.61.1"

GITHUB_MIRRORS = [
    "https://ghfast.top/",
    "https://gh-proxy.com/",
    "https://github.com/",
]


def get_keys_dir() -> Path:
    d = Path(__file__).resolve().parent.parent / ".keys"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure_ssh_keypair() -> Tuple[Path, str]:
    """Load imported Aliyun .pem key if available, otherwise generate/load ed25519 keypair in <project>/.keys."""
    key_dir = get_keys_dir()
    aliyun_priv = key_dir / "id_aliyun_pem"
    aliyun_pub = key_dir / "id_aliyun_pem.pub"
    if aliyun_priv.exists() and aliyun_pub.exists():
        if os.name != "nt":
            os.chmod(aliyun_priv, 0o600)
        else:
            username = os.environ.get("USERNAME", "")
            if username:
                subprocess.run(
                    ["icacls", str(aliyun_priv), "/inheritance:r", "/grant:r", f"{username}:R"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        return aliyun_priv, aliyun_pub.read_text(encoding="utf-8").strip()

    priv = key_dir / "id_ed25519"
    pub = key_dir / "id_ed25519.pub"

    if not priv.exists() or not pub.exists():
        if priv.exists():
            priv.unlink()
        if pub.exists():
            pub.unlink()
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "mc-cloud-tunnel", "-f", str(priv)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if os.name != "nt":
        os.chmod(priv, 0o600)
    else:
        username = os.environ.get("USERNAME", "")
        if username:
            subprocess.run(
                ["icacls", str(priv), "/inheritance:r", "/grant:r", f"{username}:R"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    return priv, pub.read_text(encoding="utf-8").strip()


def _detect_local_frp_asset() -> Tuple[str, bool]:
    """Return (archive_filename, is_zip) for current OS & CPU."""
    sys_name = platform.system().lower()
    machine = platform.machine().lower()

    if sys_name == "windows" or os.name == "nt":
        arch = "arm64" if "arm" in machine or "aarch64" in machine else "amd64"
        return f"frp_{FRP_VERSION}_windows_{arch}.zip", True
    elif sys_name == "darwin":
        arch = "arm64" if "arm" in machine or "aarch64" in machine else "amd64"
        return f"frp_{FRP_VERSION}_darwin_{arch}.tar.gz", False
    else:
        arch = "arm64" if "arm" in machine or "aarch64" in machine else "amd64"
        return f"frp_{FRP_VERSION}_linux_{arch}.tar.gz", False


def _download_with_mirrors(rel_github_path: str, timeout: int = 45) -> bytes:
    """Download a GitHub release asset trying Mainland China mirrors first, then direct GitHub."""
    last_err: Optional[Exception] = None
    for prefix in GITHUB_MIRRORS:
        if prefix.endswith("github.com/"):
            url = f"{prefix}{rel_github_path}"
        else:
            url = f"{prefix}https://github.com/{rel_github_path}"
        try:
            print(f"  -> 正在下载组件: {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "mc-cloud-tunnel/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if len(data) > 100_000:  # Sanity check (>100KB)
                    return data
        except Exception as e:
            last_err = e
            print(f"     (节点连接失败，自动切换下一个下载源: {e})")
    raise RuntimeError(f"无法下载 FRP 组件，请检查网络或代理设置: {last_err}")


def _extract_single_binary(archive_bytes: bytes, is_zip: bool, binary_name: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if is_zip:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for member in zf.namelist():
                if Path(member).name == binary_name:
                    dest.write_bytes(zf.read(member))
                    break
            else:
                raise RuntimeError(f"压缩包中未找到 {binary_name}")
    else:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if Path(member.name).name == binary_name:
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        raise RuntimeError(f"无法解压 {binary_name}")
                    dest.write_bytes(fobj.read())
                    break
            else:
                raise RuntimeError(f"压缩包中未找到 {binary_name}")

    if os.name != "nt":
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def ensure_frp_binaries(bin_dir: Path, need_linux_frps: bool = True) -> Tuple[Path, Optional[Path]]:
    """Ensure local frpc (for current OS) and Linux amd64 frps (for cloud upload) are cached."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    is_win = os.name == "nt"
    frpc_name = "frpc.exe" if is_win else "frpc"
    sys_tag = f"{platform.system().lower()}_{platform.machine().lower()}"
    local_frpc = bin_dir / f"{sys_tag}_{frpc_name}"

    if not local_frpc.exists():
        asset_name, is_zip = _detect_local_frp_asset()
        rel = f"fatedier/frp/releases/download/v{FRP_VERSION}/{asset_name}"
        raw = _download_with_mirrors(rel)
        _extract_single_binary(raw, is_zip, frpc_name, local_frpc)

    linux_frps: Optional[Path] = None
    if need_linux_frps:
        linux_frps = bin_dir / "linux_amd64_frps"
        if not linux_frps.exists():
            asset_name = f"frp_{FRP_VERSION}_linux_amd64.tar.gz"
            rel = f"fatedier/frp/releases/download/v{FRP_VERSION}/{asset_name}"
            raw = _download_with_mirrors(rel)
            _extract_single_binary(raw, False, "frps", linux_frps)

    return local_frpc, linux_frps


def build_frps_toml(frp_port: int, auth_token: str) -> str:
    return (
        f"bindPort = {frp_port}\n"
        f'auth.method = "token"\n'
        f'auth.token = "{auth_token}"\n'
        f"transport.tcpMux = false\n"
    )


def build_frpc_toml(
    server_ip: str,
    frp_port: int,
    auth_token: str,
    tunnels: List[Dict[str, Any]],
) -> str:
    lines = [
        f'serverAddr = "{server_ip}"',
        f"serverPort = {frp_port}",
        "loginFailExit = false",
        'auth.method = "token"',
        f'auth.token = "{auth_token}"',
        "transport.tcpMux = false",
        "transport.poolCount = 5",
        "",
    ]
    for t in tunnels:
        name = t["name"]
        proto = t.get("protocol", "tcp").lower()
        lport = int(t["local_port"])
        rport = int(t["remote_port"])
        lines.extend(
            [
                "[[proxies]]",
                f'name = "{name}"',
                f'type = "{proto}"',
                'localIP = "127.0.0.1"',
                f"localPort = {lport}",
                f"remotePort = {rport}",
                "",
            ]
        )
    return "\n".join(lines)


def generate_cloud_init_script(ssh_pubkey: str, frp_port: int, auth_token: str) -> str:
    """
    Generate Cloud-Init bash script for Ubuntu/Debian/AliyunLinux:
    1. Injects SSH public key for passwordless deploy/fallback
    2. Enables Google TCP BBR congestion control (reduces MC latency spikes)
    3. Auto-downloads and starts frps systemd service (so even manual Web Console creation works with zero SSH!)
    """
    frps_toml = build_frps_toml(frp_port, auth_token)
    return f"""#!/bin/bash
set -e

# 1. Inject SSH key
mkdir -p /root/.ssh
chmod 700 /root/.ssh
if ! grep -qF "{ssh_pubkey}" /root/.ssh/authorized_keys 2>/dev/null; then
  echo "{ssh_pubkey}" >> /root/.ssh/authorized_keys
fi
chmod 600 /root/.ssh/authorized_keys

# 2. Enable TCP BBR for smoother Minecraft packets
cat >/etc/sysctl.d/99-mc-bbr.conf <<'EOF'
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
EOF
sysctl --system >/dev/null 2>&1 || true

# 3. Open firewall if ufw/firewalld is active
if command -v ufw >/dev/null 2>&1; then
  ufw disable >/dev/null 2>&1 || true
fi

# 4. Write frps config & systemd service
mkdir -p /opt/frp
cat >/opt/frp/frps.toml <<'EOF'
{frps_toml}EOF

cat >/etc/systemd/system/frps.service <<'EOF'
[Unit]
Description=FRP Server for Minecraft Tunnel
After=network.target

[Service]
Type=simple
ExecStart=/opt/frp/frps -c /opt/frp/frps.toml
Restart=always
RestartSec=2
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF

# 5. Try fast auto-download of frps in background (SSH uploader also acts as instant fallback)
if [ ! -x /opt/frp/frps ]; then
  ARCH=$(uname -m)
  if [ "$ARCH" = "aarch64" ]; then FRP_ARCH="arm64"; else FRP_ARCH="amd64"; fi
  TAR_NAME="frp_{FRP_VERSION}_linux_${{FRP_ARCH}}.tar.gz"
  for PREFIX in "https://ghfast.top/https://github.com/" "https://gh-proxy.com/https://github.com/" "https://github.com/"; do
    if curl -fsSL --connect-timeout 8 --max-time 40 "${{PREFIX}}fatedier/frp/releases/download/v{FRP_VERSION}/${{TAR_NAME}}" -o /tmp/frp.tar.gz; then
      tar -xzf /tmp/frp.tar.gz -C /tmp
      if [ ! -x /opt/frp/frps ]; then
        cp "/tmp/frp_{FRP_VERSION}_linux_${{FRP_ARCH}}/frps" /opt/frp/frps.dl
        chmod +x /opt/frp/frps.dl
        mv /opt/frp/frps.dl /opt/frp/frps
      fi
      rm -rf /tmp/frp*
      break
    fi
  done
fi

if [ -x /opt/frp/frps ]; then
  systemctl daemon-reload
  systemctl enable frps >/dev/null 2>&1 || true
  systemctl restart frps
fi
"""


def wait_tcp_port(host: str, port: int, timeout_sec: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_sec):
            return True
    except OSError:
        return False


def ensure_remote_frps_ready(
    host: str,
    frp_port: int,
    auth_token: str,
    ssh_privkey: Path,
    linux_frps: Optional[Path],
) -> None:
    """
    Wait for remote frps port to come up (via Cloud-Init).
    If SSH is up first and frps isn't listening yet, push cached linux_frps via SCP immediately!
    """
    print(f"  -> 正在检测云服务器 ({host}:{frp_port}) 穿透服务端状态...")
    for attempt in range(30):
        if wait_tcp_port(host, frp_port, timeout_sec=1.5):
            print(f"  -> 云端 frps 已就绪 ({host}:{frp_port})！")
            return

        # Try pushing directly over SSH immediately if port 22 is open and frps isn't up yet
        if linux_frps and linux_frps.exists() and wait_tcp_port(host, 22, timeout_sec=1.5):
            ssh_opts = [
                "-i",
                str(ssh_privkey),
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ConnectTimeout=6",
                "-o",
                "BatchMode=yes",
            ]
            # Check if SSH auth succeeds
            chk = subprocess.run(
                ["ssh", *ssh_opts, f"root@{host}", "systemctl is-active frps || echo NEED_DEPLOY"],
                capture_output=True,
                text=True,
            )
            if chk.returncode == 0:
                if "active" in chk.stdout.strip().splitlines():
                    time.sleep(1)
                    continue
                print("  -> SSH 已用密钥免密连通！正在自动部署 BBR 加速与 frps 穿透服务（约 3 秒）...")
                setup_env_cmd = (
                    "mkdir -p /opt/frp && "
                    "printf 'net.core.default_qdisc=fq\\nnet.ipv4.tcp_congestion_control=bbr\\n' >/etc/sysctl.d/99-mc-bbr.conf && "
                    "sysctl --system >/dev/null 2>&1 || true; "
                    "if command -v ufw >/dev/null 2>&1; then ufw disable >/dev/null 2>&1 || true; fi; "
                    "printf '[Unit]\\nDescription=FRP Server for Minecraft Tunnel\\nAfter=network.target\\n\\n"
                    "[Service]\\nType=simple\\nExecStart=/opt/frp/frps -c /opt/frp/frps.toml\\nRestart=always\\nRestartSec=2\\nLimitNOFILE=65535\\n\\n"
                    "[Install]\\nWantedBy=multi-user.target\\n' >/etc/systemd/system/frps.service"
                )
                subprocess.run(
                    ["ssh", *ssh_opts, f"root@{host}", setup_env_cmd],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as tf:
                    tf.write(build_frps_toml(frp_port, auth_token))
                    tmp_toml = tf.name
                try:
                    subprocess.run(
                        ["scp", *ssh_opts, str(linux_frps), f"root@{host}:/opt/frp/frps.new"],
                        check=True,
                        stdout=subprocess.DEVNULL,
                    )
                    subprocess.run(
                        ["scp", *ssh_opts, tmp_toml, f"root@{host}:/opt/frp/frps.toml"],
                        check=True,
                        stdout=subprocess.DEVNULL,
                    )
                finally:
                    Path(tmp_toml).unlink(missing_ok=True)

                remote_cmd = (
                    "mv /opt/frp/frps.new /opt/frp/frps && chmod +x /opt/frp/frps && "
                    "systemctl daemon-reload && systemctl enable --now frps && systemctl restart frps"
                )
                subprocess.run(["ssh", *ssh_opts, f"root@{host}", remote_cmd], check=True)
                time.sleep(1.5)
                if wait_tcp_port(host, frp_port, timeout_sec=2.0):
                    print(f"  -> 云端 frps 推送启动成功 ({host}:{frp_port})！")
                    return

        time.sleep(2.5)

    raise RuntimeError(
        f"无法连接到云端 {host}:{frp_port}。请检查云服务器安全组是否放行了 TCP {frp_port} 和 MC 端口（如 25565）。"
    )


def copy_to_clipboard(text: str) -> bool:
    """Copy text to macOS or Windows clipboard without external dependencies."""
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            return True
        elif sys_name == "windows" or os.name == "nt":
            subprocess.run(["clip"], input=text.encode("utf-8"), check=True)
            return True
    except Exception:
        pass
    return False


def start_local_frpc_background(
    frpc_bin: Path,
    work_dir: Path,
    server_ip: str,
    frp_port: int,
    auth_token: str,
    tunnels: List[Dict[str, Any]],
) -> int:
    """Spawn frpc detached in background (for Prism Launcher Pre-launch hook) and return its PID."""
    frpc_toml_path = work_dir / ".runtime_frpc.toml"
    frpc_toml_path.write_text(
        build_frpc_toml(server_ip, frp_port, auth_token, tunnels),
        encoding="utf-8",
    )
    log_path = work_dir / ".prism_frpc.log"
    log_f = open(log_path, "wb")
    kwargs: Dict[str, Any] = {
        "stdout": log_f,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NO_WINDOW
        kwargs["creationflags"] = 0x00000008 | 0x08000000
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([str(frpc_bin), "-c", str(frpc_toml_path)], **kwargs)
    return proc.pid


def stop_background_pid(pid: int) -> None:
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.kill(pid, 15)
    except Exception:
        pass


def ask_desktop_enable_tunnel() -> bool:
    """
    Pop up a native OS dialog asking whether to enable cloud multiplayer for this launch.
    Defaults to Singleplayer (False) so pressing Enter or timing out never spends cloud money.
    """
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            script = (
                'button returned of (display dialog "本次启动 Minecraft 是否开启云端联机穿透？" '
                'with title "MC 云联机开关" buttons {"仅单人游玩", "开启云联机"} '
                'default button "仅单人游玩" giving up after 15)'
            )
            res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
            return "开启云联机" in res.stdout
        elif sys_name == "windows" or os.name == "nt":
            ps_cmd = (
                "Add-Type -AssemblyName PresentationFramework; "
                "[System.Windows.MessageBox]::Show("
                "'本次启动 Minecraft 是否开启云端联机穿透？（选【否】直接单人游玩，不开云电脑）', "
                "'MC 云联机开关', 'YesNo', 'Question', 'No')"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                capture_output=True,
                text=True,
            )
            return res.stdout.strip().lower() == "yes"
    except Exception:
        pass
    return False


def send_desktop_alert(title: str, message: str) -> None:
    """Pop up a native OS notification on macOS or Windows so fullscreen MC players see traffic alerts."""
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            safe_msg = message.replace('"', '\\"')
            safe_title = title.replace('"', '\\"')
            subprocess.Popen(
                [
                    "osascript",
                    "-e",
                    f'display notification "{safe_msg}" with title "{safe_title}" sound name "Glass"',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif sys_name == "windows" or os.name == "nt":
            safe_msg = message.replace("'", "''")
            safe_title = title.replace("'", "''")
            ps_cmd = (
                "[console]::beep(1000,400); "
                "Add-Type -AssemblyName PresentationFramework; "
                f"[System.Windows.MessageBox]::Show('{safe_msg}', '{safe_title}', 'OK', 'Warning')"
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def run_local_frpc_foreground(
    frpc_bin: Path,
    work_dir: Path,
    server_ip: str,
    frp_port: int,
    auth_token: str,
    tunnels: List[Dict[str, Any]],
    traffic_getter: Optional[Any] = None,
    traffic_guard: Optional[Dict[str, Any]] = None,
) -> int:
    frpc_toml_path = work_dir / ".runtime_frpc.toml"
    frpc_toml_path.write_text(
        build_frpc_toml(server_ip, frp_port, auth_token, tunnels),
        encoding="utf-8",
    )
    main_mc_port = tunnels[0]["remote_port"] if tunnels else 25565
    local_mc_port = tunnels[0]["local_port"] if tunnels else 25565

    guard = traffic_guard or {}
    free_quota_gb = float(guard.get("free_quota_gb", 20.0))
    warn_gb = float(guard.get("warn_at_gb", 15.0))
    crit_gb = float(guard.get("critical_at_gb", 18.0))
    stop_gb = float(guard.get("auto_stop_at_gb", 19.2))

    initial_used: Optional[float] = None
    if callable(traffic_getter):
        res = traffic_getter()
        if res is not None:
            initial_used = res[0]

    print("\n" + "=" * 64)
    print("  Minecraft 云穿透隧道已建立！即开即玩！")
    print("=" * 64)
    print(f"  [你自己玩] 直接在当前局域网世界游玩 (或连 127.0.0.1:{local_mc_port}，0云流量)")
    print(f"  [朋友联机] 发给朋友的服务器地址: {server_ip}:{main_mc_port}")
    if len(tunnels) > 1:
        for extra in tunnels[1:]:
            print(
                f"  [附加端口] {extra['name']} ({extra.get('protocol', 'tcp').upper()}): "
                f"本地 {extra['local_port']} <-> 公网 {server_ip}:{extra['remote_port']}"
            )
    if initial_used is not None:
        remain = max(0.0, free_quota_gb - initial_used)
        stop_tip = f"，满 {stop_gb:.1f}GB 自动熔断防超额" if stop_gb > 0 else ""
        print(
            f"  [流量守卫] 本月阿里云免费流量已用: {initial_used:.2f} GB / {free_quota_gb:.1f} GB "
            f"(剩余 {remain:.2f} GB{stop_tip})"
        )
    print("-" * 64)
    print("  保持本窗口开启即可联机；不玩时按 Ctrl + C 停止并可一键释放云服务器！")
    print("=" * 64 + "\n")

    proc = subprocess.Popen([str(frpc_bin), "-c", str(frpc_toml_path)])
    stop_event = threading.Event()

    if callable(traffic_getter):
        def _watchdog() -> None:
            warned_1 = False
            warned_2 = False
            last_whole_gb = int(initial_used) if initial_used is not None else 0

            while not stop_event.wait(120.0):
                if proc.poll() is not None:
                    break
                info = traffic_getter()
                if info is None:
                    continue
                used_gb = info[0]
                remain_gb = max(0.0, free_quota_gb - used_gb)

                if int(used_gb) > last_whole_gb:
                    last_whole_gb = int(used_gb)
                    print(
                        f"\n  [流量播报] 本月免费流量已用 {used_gb:.2f} GB / {free_quota_gb:.1f} GB "
                        f"(剩余 {remain_gb:.2f} GB)"
                    )

                if stop_gb > 0 and used_gb >= stop_gb:
                    msg = (
                        f"本月免费流量已达 {used_gb:.2f} GB（触发 {stop_gb:.1f} GB 安全熔断线），"
                        "已自动断开公网联机防止超出 20GB 免费额度！"
                    )
                    print(f"\n  [!!! 流量安全熔断 !!!] {msg}\n")
                    send_desktop_alert("MC 流量达到免费安全上限", msg)
                    proc.terminate()
                    break
                elif crit_gb > 0 and used_gb >= crit_gb and not warned_2:
                    warned_2 = True
                    warned_1 = True
                    msg = f"本月免费流量已用 {used_gb:.2f} GB，仅剩 {remain_gb:.2f} GB！"
                    print(f"\n  [!! 流量紧急预警 !!] {msg}\n")
                    send_desktop_alert("MC 阿里云流量紧急预警 (90%)", msg)
                elif warn_gb > 0 and used_gb >= warn_gb and not warned_1:
                    warned_1 = True
                    msg = f"本月免费流量已用 {used_gb:.2f} GB / {free_quota_gb:.1f} GB（剩余 {remain_gb:.2f} GB）。"
                    print(f"\n  [! 流量提醒 !] {msg}\n")
                    send_desktop_alert("MC 阿里云流量提醒 (75%)", msg)

        threading.Thread(target=_watchdog, daemon=True).start()

    try:
        return proc.wait()
    except KeyboardInterrupt:
        print("\n  -> 收到退出信号，正在关闭本地穿透进程...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 0
    finally:
        stop_event.set()


def run_end_to_end_ping_test(
    frpc_bin: Path,
    work_dir: Path,
    server_ip: str,
    frp_port: int,
    auth_token: str,
    remote_port: int = 25565,
) -> bool:
    """
    Test the cloud FRP tunnel end-to-end WITHOUT needing Minecraft client or server installed!
    Spins up a temporary local echo socket, maps it to remote_port via frpc, and connects via public IP.
    """
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(2)
    temp_local_port = srv_sock.getsockname()[1]

    magic_token = f"MC_TUNNEL_OK_{secrets.token_hex(6)}".encode("utf-8")

    def _echo_worker() -> None:
        srv_sock.settimeout(12.0)
        try:
            conn, _ = srv_sock.accept()
            with conn:
                conn.sendall(magic_token)
        except OSError:
            pass
        finally:
            srv_sock.close()

    t = threading.Thread(target=_echo_worker, daemon=True)
    t.start()

    test_toml = work_dir / ".selftest_frpc.toml"
    test_toml.write_text(
        build_frpc_toml(
            server_ip,
            frp_port,
            auth_token,
            [{"name": "mc-selftest", "protocol": "tcp", "local_port": temp_local_port, "remote_port": remote_port}],
        ),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [str(frpc_bin), "-c", str(test_toml)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        time.sleep(2.5)
        with socket.create_connection((server_ip, remote_port), timeout=6.0) as client:
            received = client.recv(64)
            return received == magic_token
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        test_toml.unlink(missing_ok=True)
