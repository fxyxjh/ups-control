# UPS Control — APC Back-UPS BK650M2-CH 控制程序

UPS 状态监控、停电自动关机编排、通知推送。专为运行虚拟机（KVM/libvirt）和远程主机的家庭服务器设计。

## 功能

- **多后端支持** — 自动检测 apcaccess（apcupsd）、upower（D-Bus）、NUT（upsc）
- **停电自动关机编排** — 停电后按序关闭 VM → 远程主机 → 宿主机（低电量阈值触发），顺序和延迟均可配置
- **市电恢复自动启动** — VM 自动开机，NAS 等远程主机支持 WOL 网络唤醒
- **WOL 网络唤醒** — 服务启动时和市电恢复后自动发送魔术包
- **通知推送** — 桌面弹窗（notify-send）、SMTP 邮件、Webhook（企业微信/钉钉等）
- **Web 状态页** — 实时显示 UPS 数据、事件历史、在线配置修改
- **远程 SSH 关机** — 并行关闭 Linux / Windows / Synology 主机
- **纯标准库** — 无第三方 Python 包依赖

## 快速开始

```bash
# 查看 UPS 状态
python3 ups_control.py status

# 启动 Web 状态页（浏览器打开 http://127.0.0.1:8081）
python3 ups_control.py web

# 持续监控（停电自动关机）
python3 ups_control.py monitor

# 实时仪表盘
python3 ups_control.py dashboard
```

## CLI 命令

| 命令 | 说明 |
|------|------|
| `status` | 查看 UPS 实时状态（支持 `--json`） |
| `monitor` | 持续监控 + 停电自动关机编排 |
| `dashboard` | 终端实时仪表盘（2 秒刷新） |
| `history` | 查看历史事件（`-n` 指定条数） |
| `config` | 查看配置 |
| `config set <键> <值>` | 修改配置（支持点分隔嵌套，省略值则交互式输入） |
| `web` | 启动 Web 状态页（`-p` 指定端口，`-b` 指定绑定地址） |
| `remote-hosts list` | 列出远程主机 |
| `remote-hosts add` | 交互式添加远程主机 |
| `remote-hosts remove <名称\|序号>` | 删除远程主机 |
| `remote-hosts enable <名称\|序号>` | 启用远程主机 |
| `remote-hosts disable <名称\|序号>` | 禁用远程主机 |
| `install` | 安装 systemd 服务 |
| `test-notify` | 测试通知管道 |

## 关机编排

停电后的关机流程：

```
停电(t=0) → t=30s 关 VM → t=30s 关远程主机 → 电池降到阈值 → 关宿主机
```

- **VM 和远程主机**：停电后按配置的延迟时间触发（`vm_shutdown_delay` / `remote_shutdown_delay`）
- **宿主机**：由电池电量阈值触发（`low_battery_threshold`），与计时无关
- **关机顺序**：可通过 `shutdown_order` 配置为 `vms_first` 或 `remote_first`
- **低电量保底**：电量降到阈值时，若 VM/远程主机尚未关闭则立即触发

市电恢复后自动启动之前关机的 VM，并发送 WOL 魔术包唤醒配置了 MAC 地址的 NAS。

## Web 界面

```bash
python3 ups_control.py web
```

打开 `http://127.0.0.1:8081` 查看：

- 实时 UPS 状态（电量/电压/负载/续航）
- 最近事件时间线
- 电池电量趋势指示
- 在线配置修改页面（`/settings`）

API 端点：

| 路径 | 说明 |
|------|------|
| `GET /api/status` | UPS 实时状态 JSON |
| `GET /api/history?limit=50` | 事件历史 |
| `GET /api/config` | 当前配置 |
| `POST /api/config` | 批量更新配置 |

## 配置

配置文件 `~/.ups_control.json`，通过 `config set` 命令管理。

主要配置项：

| 键 | 默认值 | 说明 |
|---|---|---|
| `backend` | `auto` | UPS 后端（auto/apcaccess/upower/nut） |
| `poll_interval` | `5` | 轮询间隔（秒） |
| `low_battery_threshold` | `60` | 低电量关机阈值（%） |
| `shutdown_vms` | `true` | 停电时关闭虚拟机 |
| `vm_shutdown_delay` | `30` | 停电后 N 秒关 VM |
| `remote_shutdown_delay` | `30` | 停电后 N 秒关远程主机 |
| `shutdown_order` | `vms_first` | 关机顺序 |
| `restart_vms_on_ac_restore` | `true` | 市电恢复后启动 VM |
| `wol_enabled` | `false` | 启用 WOL 网络唤醒 |
| `wol_broadcast` | `255.255.255.255` | WOL 广播地址 |

完整配置说明见 [config.md](config.md)。

## 远程主机

管理远程主机（通过 SSH 关机）：

```bash
python3 ups_control.py remote-hosts add          # 交互式添加
python3 ups_control.py remote-hosts list         # 列出
python3 ups_control.py remote-hosts remove <id>  # 删除
python3 ups_control.py remote-hosts enable <id>  # 启用
python3 ups_control.py remote-hosts disable <id> # 禁用
```

支持三种类型：`linux`、`windows`、`synology`。Synology 类型可配置 MAC 地址用于 WOL 唤醒。

## 通知设置

支持三种通知渠道：

```bash
python3 ups_control.py config set notify.enabled true

# SMTP 邮件
python3 ups_control.py config set notify.smtp_host smtp.qq.com
python3 ups_control.py config set notify.smtp_user user@qq.com
python3 ups_control.py config set notify.smtp_pass ******

# Webhook（企业微信/钉钉等）
python3 ups_control.py config set notify.webhook_url https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
```

## 安装为系统服务

```bash
sudo python3 ups_control.py install
sudo systemctl enable ups-control.service
sudo systemctl start ups-control.service
```

## 环境要求

- Python 3.6+
- 仅标准库，无第三方包
- 可选依赖：`apcaccess`（apcupsd）、`upower`、`nut`（upsc）之一
- VM 管理需要 `virsh`（libvirt）
- 桌面通知需要 `notify-send`
- WOL 需要 root 权限（`SO_BINDTODEVICE`）

## 配置文件

全部位于 `$HOME` 目录下：

| 文件 | 说明 |
|------|------|
| `~/.ups_control.json` | 主配置 |
| `~/.ups_remote_hosts.json` | 远程主机列表 |
| `~/.ups_history.json` | 事件历史 |
| `~/.ups_notify_queue.json` | 通知队列 |
| `~/.ups_control.log` | 日志（root 用户为 `/var/log/ups-control.log`） |

## 许可

MIT
