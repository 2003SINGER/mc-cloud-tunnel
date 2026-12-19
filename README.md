# mc-cloud-tunnel

面向 **macOS & Windows 双端**的 Minecraft 本地联机穿透工具。基于 **FRP** 与 **阿里云 / 华为云按量付费 ECS**，实现“开服时自动创建云中转机、下线时自动连同硬盘彻底销毁”，无需常年租用固定服务器。

## 核心特性

- **零第三方 Python 依赖**：仅使用 Python 3 标准库实现云 API 签名、VPC/安全组配置、ECS 创建/销毁与 SSH/SCP 部署，无需 `pip install`。
- **即开即玩、闲置零残留**：游玩时按需创建按量付费实例（默认 `cn-chengdu`，可在 `config.json` 中自定义地域与规格）；下线时彻底释放实例与系统盘，避免停机硬盘持续计费。
- **自动复用已有实例**：支持自动探测同地域内已运行的兼容 ECS 实例并通过云助手复用，减少重复开停机等待。
- **流量守卫（阿里云 CDT）**：通过阿里云 CDT 账单接口监控当月免费流量额度（默认 `20 GB`），在 `15 GB` / `18 GB` 弹出系统通知，到达 `19.2 GB` 自动熔断防超额（阈值可在 `config.json` 调整）。
- **TCP + UDP 双协议支持**：默认同时转发 Minecraft Java TCP（`25565`）与 Simple Voice Chat UDP（`24454`）。
- **Prism Launcher 无缝集成**：提供 `prism-start` / `prism-stop` 钩子，可在启动游戏前弹出单人/联机选择框，异步拉起云端中转而不阻塞游戏启动，退出游戏后自动清理。
- **跨平台双击脚本**：内置 macOS（`.command`）与 Windows（`.bat`）快捷入口，以及可选的本地 MC 服务端初始化脚本。

---

## 环境要求

- **Python 3.8+**（Windows 安装时请勾选 `Add Python to PATH`）
- **Git**
- **系统自带 SSH 客户端**（macOS 与 Windows 10/11 默认已包含）
- 阿里云或华为云账号及具有 ECS / VPC / 安全组操作权限的 AccessKey

> **安全与计费提醒**
> 1. 强烈建议使用云厂商的 **RAM / IAM 子账号最小权限密钥**，不要直接使用主账号密钥。
> 2. 密钥仅保存在本地 `config.json` 中，已被 `.gitignore` 忽略；切勿手动强制提交。
> 3. 本工具会调用云厂商 API 创建按量付费资源，实际费用、地域可用性、免费流量额度及余额门槛请以各云厂商最新官方文档与控制台为准。每次游玩结束后建议执行 `python3 tunnel.py status` 确认无遗留实例。

---

## 快速开始

### 1. 克隆仓库并初始化配置

```bash
git clone https://github.com/2003SINGER/mc-cloud-tunnel.git
cd mc-cloud-tunnel
```

双击运行 **`1-初始化配置-Win.bat`**（Windows）或 **`1-初始化配置-Mac.command`**（macOS），按提示选择云厂商、地域并填入 AccessKey。配置完成后会自动生成本地 `config.json` 与供网页控制台手动建机使用的 `cloud-init.sh`。

### 2. 开启本地游戏 / 服务端

- **局域网开放**：启动 Minecraft → 进入存档 → `ESC` → **对局域网开放** → 端口填 `25565`（较老版本若无法指定端口，请记下聊天框显示的端口号）。
- **本地独立服（可选）**：双击运行 **`4-安装本地MC服务端-Win.bat`** / **`4-安装本地MC服务端-Mac.command`** 按引导生成启动脚本。

### 3. 启动穿透

- Windows 双击 **`2-一键开穿透-Win.bat`**
- macOS 双击 **`2-一键开穿透-Mac.command`**

等待云实例创建及 FRP 部署完成后，终端会输出 **`公网IP:25565`**（同时自动尝试复制到剪贴板），发给联机伙伴即可直连；本机仍直接连接局域网世界或 `127.0.0.1:25565`，不消耗云端公网流量。

### 4. 下线销毁

退出游戏后，切回终端按 **`Ctrl + C`** 并确认销毁，或直接双击 **`3-一键销毁云主机-Win.bat`** / **`3-一键销毁云主机-Mac.command`**，彻底释放云主机与系统盘。

---

## 常用命令行

```bash
python3 tunnel.py init               # 交互式初始化配置并生成 cloud-init.sh
python3 tunnel.py launch             # 交互式引导模式（双击脚本默认入口）
python3 tunnel.py up                 # 全自动：创建/复用按量实例 -> 部署 frps -> 建立穿透
python3 tunnel.py status             # 检查当前是否存在未释放的云实例
python3 tunnel.py down               # 销毁本工具创建的云实例
python3 tunnel.py connect <公网IP>    # 半自动：连接网页控制台手动创建的云主机
python3 tunnel.py selftest [公网IP]   # 免装 MC 客户端测试本地到公网端口的连通性
```

### Prism Launcher 自动钩子（可选）

在实例的 `设置 -> 自定义命令` 中分别配置：

- 启动前命令：`python3 <仓库路径>/tunnel.py prism-start`
- 退出后命令：`python3 <仓库路径>/tunnel.py prism-stop`

---

## 配置说明（`config.example.json`）

| 字段 | 说明 |
| --- | --- |
| `provider` | 云厂商：`aliyun` 或 `huawei` |
| `frp_port` | FRP 服务端通信端口（默认 `7000`） |
| `frp_token` | FRP 认证令牌（`init` 时自动生成随机密钥） |
| `tunnels` | 端口转发列表，支持 `tcp` / `udp` |
| `aliyun.region_id` | 阿里云地域（默认 `cn-chengdu`） |
| `aliyun.spot` | 是否启用抢占式实例（默认 `false`） |
| `aliyun.instance_type` | 指定实例规格；留空时按内置候选列表自动探测可用规格 |
| `aliyun.traffic_guard` | 月度流量告警与自动熔断阈值（GB） |
| `huawei.region_id` | 华为云地域（默认 `cn-east-3`） |

---

## 仓库结构

```text
mc-cloud-tunnel/
├── tunnel.py                  # CLI 主入口与 Prism Launcher 钩子
├── setup_mc_server.py         # 本地 Minecraft 服务端辅助安装脚本
├── config.example.json        # 配置模板
├── mc_tunnel/
│   ├── aliyun.py              # 阿里云 API 客户端（零依赖）
│   ├── huawei.py              # 华为云 API 客户端（零依赖）
│   └── deployer.py            # FRP 下载、cloud-init 生成、SSH/SCP 部署与隧道管理
├── 1-初始化配置-*.{bat,command}
├── 2-一键开穿透-*.{bat,command}
├── 3-一键销毁云主机-*.{bat,command}
└── 4-安装本地MC服务端-*.{bat,command}
```

## 开源说明

本工具仅作为网络与云资源自动化辅助脚本提供。下载的 FRP 二进制组件遵循其上游仓库开源协议；Minecraft 为 Mojang / Microsoft 的商标。
