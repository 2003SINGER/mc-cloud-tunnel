#!/usr/bin/env python3
"""
一键在本地（macOS / Windows）搭建原版 / 轻量 Mod 通用的 Fabric Minecraft Java 服务端。
特点：
- 不加 Mod 时行为与官方原版 100% 一致（原版客户端可直接进服！）
- 随时可往 server/mods 文件夹塞入锂 (Lithium)、铁氧体磁芯 (FerriteCore) 或简单语音等轻量 Mod
- 整个 server 文件夹可在 Mac 与 Windows 之间直接复制无缝接着玩
"""

from __future__ import annotations

import json
import os
import stat
import sys
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SERVER_DIR = ROOT_DIR / "mc-server"


def _fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "mc-cloud-tunnel/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    print("=== 本地 Minecraft Java (Fabric 原版/轻量Mod两用) 服务端一键安装 ===")
    print("正在查询官方最新稳定版本列表...")

    default_mc = "1.21.4"
    try:
        games = [g["version"] for g in _fetch_json("https://meta.fabricmc.net/v2/versions/game") if g.get("stable")]
        if games:
            default_mc = games[0]
            print(f"热门版本参考: {', '.join(games[:6])} (以及经典 Mod 版 1.21.1 / 1.20.1)")
    except Exception:
        print("热门版本参考: 1.21.4, 1.21.1, 1.20.1")

    mc_ver = input(f"1. 输入你想开的 MC 版本号 (直接回车默认 {default_mc}): ").strip() or default_mc
    mem_gb = input("2. 分配给服务端的最大内存 GB 数 (原版/轻量Mod建议 4，直接回车默认 4): ").strip() or "4"
    online_ans = input("3. 你的联机朋友是否全部使用微软正版账号？[Y/n] (直接回车默认开启正版验证): ").strip().lower()
    online_mode = "false" if online_ans in ("n", "no") else "true"

    print("\n正在获取最新 Fabric Loader 与 Installer 版本...")
    loaders = _fetch_json(f"https://meta.fabricmc.net/v2/versions/loader/{mc_ver}")
    if not loaders:
        raise RuntimeError(f"未找到支持 MC {mc_ver} 的 Fabric 版本，请检查版本号拼写。")
    loader_ver = loaders[0]["loader"]["version"]

    installers = [i for i in _fetch_json("https://meta.fabricmc.net/v2/versions/installer") if i.get("stable")]
    installer_ver = installers[0]["version"]

    jar_url = f"https://meta.fabricmc.net/v2/versions/loader/{mc_ver}/{loader_ver}/{installer_ver}/server/jar"
    SERVER_DIR.mkdir(parents=True, exist_ok=True)
    (SERVER_DIR / "mods").mkdir(exist_ok=True)
    jar_path = SERVER_DIR / "fabric-server-launch.jar"

    print(f"正在下载整合启动核心 ({mc_ver} / Loader {loader_ver})...")
    req = urllib.request.Request(jar_url, headers={"User-Agent": "mc-cloud-tunnel/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        jar_path.write_bytes(resp.read())

    # EULA
    (SERVER_DIR / "eula.txt").write_text("eula=true\n", encoding="utf-8")

    # server.properties (only write if not existing so existing worlds/configs are preserved)
    props_path = SERVER_DIR / "server.properties"
    if not props_path.exists():
        props_path.write_text(
            "\n".join(
                [
                    "server-port=25565",
                    f"online-mode={online_mode}",
                    "motd=\\u00A7aLocal Minecraft Server \\u00A77(Powered by Cloud Tunnel)",
                    "max-players=10",
                    "view-distance=10",
                    "simulation-distance=8",
                    "network-compression-threshold=256",
                    "sync-chunk-writes=false",
                    "",
                ]
            ),
            encoding="utf-8",
        )

    jvm_flags = (
        f"-Xms2G -Xmx{mem_gb}G -XX:+UseG1GC -XX:+ParallelRefProcEnabled "
        "-XX:MaxGCPauseMillis=200 -XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC"
    )

    mac_script = SERVER_DIR / "启动MC服务端-Mac.command"
    mac_script.write_text(
        f'#!/bin/bash\ncd "$(dirname "$0")"\n'
        'if ! command -v java >/dev/null 2>&1; then\n'
        '  echo "[提示] 未检测到 Java！MC 1.20.5+ 需要 Java 21，Mac 可运行: brew install --cask temurin@21"\n'
        '  read -p "按回车退出..."\n'
        '  exit 1\n'
        'fi\n'
        f"java {jvm_flags} -jar fabric-server-launch.jar nogui\n",
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        mac_script.chmod(mac_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    win_script = SERVER_DIR / "启动MC服务端-Win.bat"
    win_script.write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'cd /d "%~dp0"\r\n'
        "where java >nul 2>nul\r\n"
        "if %errorlevel% neq 0 (\r\n"
        "  echo [提示] 未检测到 Java！请先安装 Java 21 ^(Adoptium Temurin 21^)\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        f"java {jvm_flags} -jar fabric-server-launch.jar nogui\r\n"
        "pause\r\n",
        encoding="utf-8",
    )

    print("\n[OK] 服务端准备完成！目录位置:", SERVER_DIR)
    print(f"  - macOS 启动: 双击 `{mac_script.name}`")
    print(f"  - Windows 启动: 双击 `{win_script.name}`")
    print("  - 如需加 Mod: 把对应版本的 .jar 放入 `mc-server/mods/` 文件夹即可（首次启动会自动下载官方服务端核心）。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消。")
    except Exception as e:
        print(f"\n[错误] {e}", file=sys.stderr)
        sys.exit(1)
