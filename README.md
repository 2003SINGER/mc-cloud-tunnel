# mc-cloud-tunnel：Minecraft 本地联机 + 阿里云/华为云即开即玩穿透

专为 **macOS + Windows 双端本地游玩（Prism Launcher 对局域网开放 / 本地独立服）**、配合 **阿里云/华为云按量付费代金券** 打造的一键穿透与云实例自动创建/销毁工具。

- **零第三方依赖**：纯 Python 3 标准库编写，无需 `pip install` 任何包。
- **闲置 0 扣费**：玩时自动购买成都 `ecs.e-c1m1.large`（`cloud_essd_entry` 20G + 100Mbps 按流量计费），下线按 `Ctrl+C` 连机器带硬盘彻底销毁释放，绝无停机硬盘残留扣费。
- **20GB 免费流量守卫**：实时对接阿里云官方 CDT 账单接口，自动在 15GB / 18GB 弹系统桌面通知，满 `19.2GB` 自动熔断防超额。

---

## Windows 电脑首次拉取与配置（仅需做一次）

1. 确保电脑已安装 **Python 3.8+**（安装时勾选 `Add Python to PATH`）和 **Git**。
2. 拉取本仓库：
   ```powershell
   git clone https://github.com/2003SINGER/mc-cloud-tunnel.git
   cd mc-cloud-tunnel
   ```
3. 双击运行 **`1-初始化配置-Win.bat`**：
   - 厂商与地域直接回车（已默认 `aliyun` + `cn-chengdu`）；
   - 粘贴你的阿里云 `AccessKeyId` 和 `AccessKeySecret` 回车保存（密钥仅保存在本地 `config.json`，已被 `.gitignore` 严格忽略，不会上传 GitHub）。

---

## 日常联机只需 3 步（Mac & Win 通用）

1. **进游戏开房**：
   打开 Prism Launcher 启动 MC → 进单人存档 → 按 `ESC` 点 **「对局域网开放」** → 端口填 **`25565`** 点开始 *(老版本若无法填端口，记下左下角聊天框显示的 5 位数字端口；若有离线账号朋友，在 Prism Launcher 给实例装个 `LAN Server Properties` 模组关闭正版验证)*。
2. **双击开穿透（自动买云主机）**：
   - macOS 双击 **`2-一键开穿透-Mac.command`**
   - Windows 双击 **`2-一键开穿透-Win.bat`**
   - 端口是 `25565` 直接**连按两下回车**，等待约 35 秒自动创建云主机并弹出 **`公网IP:25565`**，发给朋友直连即可（保持小窗口最小化别关）。
3. **打完收工（彻底销毁云主机）**：
   退出 MC 存档 → 切回穿透窗口按 **`Ctrl + C`** 并回车确认（或直接双击 **`3-一键销毁云主机`**），云主机与硬盘立即彻底释放，0 费用残留。

---

## 常用命令行速查（可选）

```bash
python tunnel.py status     # 查看当前是否有未销毁的云主机 + 本月已用免费流量额度
python tunnel.py down       # 一键强制销毁所有受管云主机
python tunnel.py selftest   # 免开 MC 客户端测试公网回环连通性
```
