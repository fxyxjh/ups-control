# CLAUDE.md

本文件为 Claude Code (claude.ai/code) 在当前仓库中工作时提供指导。

## 项目

APC Back-UPS BK650M2-CH 控制程序 — UPS 状态监控、优雅关机编排、通知推送，用于运行虚拟机和远程主机的家庭服务器。

## 常用命令

```bash
# CLI（唯一的程序入口，所有功能都通过子命令访问）
python3 ups_control.py status                # 查看 UPS 实时状态
python3 ups_control.py status --json          # JSON 格式输出状态
python3 ups_control.py monitor                # 持续监控 + 停电自动关机
python3 ups_control.py dashboard              # 终端实时仪表盘
python3 ups_control.py history                # 查看历史事件
python3 ups_control.py config                 # 查看配置和远程主机
python3 ups_control.py web                    # 启动 Web 状态页和 API（端口 8081）
python3 ups_control.py remote-hosts list      # 列出远程主机
python3 ups_control.py remote-hosts add       # 交互式添加远程主机
python3 ups_control.py remote-hosts remove <名称|序号>  # 删除远程主机
python3 ups_control.py install                # 安装 systemd 服务（需要 root）
python3 ups_control.py test-notify            # 测试通知管道
```

无构建步骤，无第三方包依赖。仅依赖 stdlib + `virsh` + `ssh` + `notify-send`（均为系统工具）。

## 架构

`ups_control.py`（约 1730 行）是整个程序的主体 — 一个仅使用标准库的单体式 CLI。结构为：一系列平铺的类定义 → CLI 命令函数 → `main()` argparse 调度器。

### 类层次

- **`UpsConfig`** — 单例缓存的 `.ups_control.json` 读写器，合并默认值。
- **`HistoryManager`** — 追加式 JSON 事件日志，存储在 `.ups_history.json`，条目数受 `history_max` 限制。
- **`Notifier`** — 通过 `notify-send`（桌面弹窗）、SMTP（邮件）、webhook（微信/钉钉）发送通知，同时写入 `.ups_notify_queue.json` 供 Hermes cron 链路消费。
- **`RemoteHostsManager`** — `.ups_remote_hosts.json` 的 CRUD 管理（远程主机列表，含 SSH 关机配置）。兼容旧版纯列表格式的自动迁移。
- **`UPSInfo`** — 数据容器，包含标准化 UPS 字段，提供 `.to_dict()` 和格式化显示。
- **`UpsBackend`** → `UpowerBackend`、`ApcaccessBackend`、`NutBackend` — 三个可插拔后端，分别封装 `upower -i`、`apcaccess status`、`upsc`。各自实现 `detect()` + `query()`。自动检测优先级：apcaccess > upower > nut。
- **`RemoteShutdown`** — 通过 `ThreadPoolExecutor` 并行 SSH 执行所有已启用远程主机的关机命令。
- **`UpsController`** — 持有后端选择、`monitor()` 循环、VM 关机/启动、远程主机关机、宿主机自关机、仪表盘循环。

### 关机编排（核心流程）

`UpsController.monitor()` 中，当进入电池供电状态时：

1. **提前 30 秒（lead）：** 通过 `virsh shutdown` 关闭虚拟机，轮询等待 + 超时 `destroy` 强制断电，中途对未关掉的 VM 补发一次关机信号。
2. **同一提前窗口：** 并行 SSH 关闭所有已启用的远程主机。
3. **低电量（60%）：** 再次确认 VM 和远程主机已全部关闭，然后 `wall` 通知所有登录用户 → 等待 10 秒 → `shutdown -h now`（备用链路：自定义命令 → `/sbin/shutdown` → `/usr/sbin/shutdown` → `systemctl poweroff` → `poweroff`）。

如果低电量触发时 VM 或远程主机还未关闭（计时器尚未到提前窗口），则立即触发关闭，不等待计时器。

市电恢复后：自动启动 VM（优先使用 `vm_auto_start_names`，为空则回退到 `vm_names`）。

### 通知管道

```
Notifier.send() → .ups_notify_queue.json
                      ↓
      check_queue.py (cron 定时任务) → .ups_pending_notify.txt → Hermes 投递
```


### 辅助脚本

| 文件 | 用途 |
|------|------|
| `check_queue.py` | Cron 任务：读取 `.ups_notify_queue.json`，通过 `.ups_notify_sent_cron.json` 去重，将新的停电/来电消息写入 `.ups_pending_notify.txt` |
| `ups_notify.py` | 独立的状态变化检测脚本（供 cron 调用）：读取 UPS 状态，与 `.ups_power_state` 比对，输出结构化变更内容 |
| `debug_queue.py` | 检查通知队列，显示已发送/待发送/已跳过条目 |
| `test_delivery.py` | 写入测试消息到 `.ups_test_notify.txt` |

### 配置文件（全部在 `$HOME` 下）

- `.ups_control.json` — 主配置（后端、阈值、通知设置）
- `.ups_remote_hosts.json` — `{host_shutdown_delay_after_remote, hosts: [...]}`（旧版纯列表格式自动迁移）
- `.ups_history.json` — 事件日志数组
- `.ups_notify_queue.json` — 待处理通知
- `.ups_power_state` — 单个单词：`ONLINE` 或 `BATTERY`

### 运行时注意事项

- 以 systemd root 服务运行时（`ups_control.py install`），程序会自动扫描 `/home/*/.ups_control.json` 检测非 root 用户的实际 HOME 目录，确保配置共享。
- 日志文件：root 用户为 `/var/log/ups-control.log`，普通用户为 `~/.ups_control.log`，支持轮转（单文件 10 MB，保留 3 个备份）。
- 远程主机 SSH 关机：Linux/Synology 通过 `nohup ... &` 后台执行；Windows 关机命令本身就是异步的，直接发送即可。
