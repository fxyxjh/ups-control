# 配置说明

## 配置文件

`~/.ups_control.json` — 主配置，所有设置通过 `config set` 命令修改。

## 使用方式

```bash
# 查看当前配置
python3 ups_control.py config

# 直接设置（非交互式）
python3 ups_control.py config set <键> <值>

# 交互式设置（省略值参数）
python3 ups_control.py config set <键>
```

键名支持点分隔嵌套，例如 `notify.smtp_to`、`notify.webhook_url`。

---

## 配置项参考

### 基本设置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `backend` | str | `"auto"` | UPS 后端。可选: `auto` 自动检测, `apcaccess`, `upower`, `nut` |
| `poll_interval` | int | `5` | 轮询间隔（秒），monitor 和 dashboard 模式下的查询频率 |
| `shutdown_cmd` | str | `"/sbin/shutdown -h now"` | 宿主机自定义关机命令，失败时自动依次尝试备用命令 |
| `history_max` | int | `1000` | 事件历史最大保存条数 |

### 关机设置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `low_battery_threshold` | int | `60` | 低电量关机阈值（百分比），电量低于此值时宿主机执行关机 |
| `shutdown_vms` | bool | `true` | 是否在停电时自动关闭虚拟机 |
| `vm_shutdown_delay` | int | `30` | 停电后 N 秒开始关闭虚拟机，独立于宿主机电量阈值 |
| `vm_shutdown_timeout` | int | `30` | 等待 VM 完全关闭的超时时间（秒），超时未关则强制断电 |
| `remote_shutdown_delay` | int | `30` | 停电后 N 秒开始关闭远程主机 |
| `shutdown_order` | str | `"vms_first"` | 关机顺序。`"vms_first"` — VM 先关再远程主机；`"remote_first"` — 远程主机先关再 VM |
| `remote_shutdown_timeout` | int | `30` | 远程主机关机的 SSH 命令超时（秒） |

#### 关机时序说明

宿主机由 **电池电量阈值** 触发关机（`low_battery_threshold`），VM 和远程主机由 **停电后固定计时** 触发关机（对应的 `_delay` 值），两者互不依赖：

```
停电(t=0) → t=30s 关VM/远程 → 电池降到阈值 → 关宿主机
           ↑ vm_shutdown_delay / remote_shutdown_delay
           ↑ shutdown_order 控制 VM 和远程主机的先后顺序
```

#### 示例

```bash
# 远程主机先关（停电后 20s），VM 后关（停电后 45s）
python3 ups_control.py config set shutdown_order remote_first
python3 ups_control.py config set remote_shutdown_delay 20
python3 ups_control.py config set vm_shutdown_delay 45
```

### 市电恢复设置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `restart_vms_on_ac_restore` | bool | `true` | 市电恢复后自动启动之前关机的虚拟机 |
| `vm_names` | list | `[]` | 要管理的虚拟机名称列表。为空时自动 virsh 检测运行中的 VM |
| `vm_auto_start_names` | list | `[]` | 市电恢复后自动启动的 VM 列表。为空时回退到 `vm_names` |

### WOL（网络唤醒）设置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `wol_enabled` | bool | `false` | 启用 WOL 唤醒（市电恢复后 + 服务启动时自动发送） |
| `wol_interfaces` | list | `[]` | 指定发送 WOL 包的网络接口白名单。空列表时自动检测物理网口 |
| `wol_broadcast` | str | `"255.255.255.255"` | WOL 广播地址。如需子网定向广播可改为 `192.168.110.255` |

#### WOL 说明

- WOL 仅在 `type="synology"` 且配置了 `mac` 地址的远程主机上生效
- 自动检测网口时，优先选 `/sys/class/net/<if>/device` 有符号链接的物理设备（PCI/USB 网卡）
- 可通过 `wol_interfaces` 白名单指定使用的网口，如 `["bond0", "enp4s0"]`

#### 示例

```bash
python3 ups_control.py config set wol_enabled true
python3 ups_control.py config set wol_interfaces '["bond0", "enp4s0"]'
python3 ups_control.py config set wol_broadcast "192.168.110.255"
```

### 通知设置

所有通知相关设置嵌套在 `notify` 键下，设置时使用点分隔路径：

```bash
python3 ups_control.py config set notify.enabled true
python3 ups_control.py config set notify.smtp_to "user@example.com"
```

#### 通知功能开关

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `notify.enabled` | bool | `false` | 总开关，启用后才会发送桌面弹窗/邮件/Webhook |

#### 桌面弹窗

系统级别，通过 `notify-send` 实现，无需额外配置。

#### SMTP 邮件

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `notify.smtp_host` | str | `""` | SMTP 服务器地址，如 `smtp.vip.163.com` |
| `notify.smtp_port` | int | `587` | SMTP 端口，465 为 SSL，587 为 STARTTLS |
| `notify.smtp_starttls` | bool | `true` | `true`=STARTTLS(587), `false`=SSL(465) |
| `notify.smtp_user` | str | `""` | SMTP 登录用户名 |
| `notify.smtp_pass` | str | `""` | SMTP 登录密码（第三方邮箱需使用授权码） |
| `notify.smtp_to` | str | `""` | 收件人邮箱。多个地址用逗号分隔，如 `"a@x.com,b@x.com"` |

#### Webhook（微信/钉钉/企业微信机器人等）

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `notify.webhook_url` | str | `""` | Webhook URL，如企业微信机器人地址 |
| `notify.webhook_payload_template` | str | *(见下文)* | JSON 模板，支持占位符替换 |
| `notify.webhook_cooldown` | int | `30` | 同类型消息限流间隔（秒），防抖动。设为 0 禁用 |

默认 payload 模板：

```json
{"msgtype": "text", "text": {"content": "【UPS {msg_type}】\n{message}"}}
```

模板支持以下动态占位符：

| 占位符 | 说明 | 示例 |
|---|---|---|
| `{msg_type}` | 消息类型 | `"停电"`, `"来电"`, `"低电量"` |
| `{message}` | 消息正文 | `"⚠ 市电中断..."` |
| `{battery_charge}` | 当前电量百分比 | `"38"` |
| `{runtime}` | 剩余续航（秒） | `"426"` |
| `{load}` | 当前负载百分比 | `"23"` |
| `{input_voltage}` | 输入电压 | `"218.0"` |
| `{output_voltage}` | 输出电压 | `"0.0"` |
| `{battery_voltage}` | 电池电压 | `"12.9"` |

示例——自定义企业微信机器人消息体：

```bash
python3 ups_control.py config set notify.webhook_payload_template '{"msgtype": "text", "text": {"content": "【UPS {msg_type}】\n{message}\n电量: {battery_charge}% | 负载: {load}%"}}'
```

---

## 远程主机配置

存储在 `~/.ups_remote_hosts.json`，通过 `remote-hosts` 子命令管理：

```bash
python3 ups_control.py remote-hosts add      # 交互式添加
python3 ups_control.py remote-hosts list     # 列出
python3 ups_control.py remote-hosts remove <名称|序号>
python3 ups_control.py remote-hosts enable <名称|序号>
python3 ups_control.py remote-hosts disable <名称|序号>
```

### 字段说明

| 字段 | 必填 | 说明 |
|---|---|---|
| `name` | 是 | 主机名称 |
| `host` | 是 | IP 地址或域名 |
| `port` | 是 | SSH 端口（默认 22） |
| `user` | 是 | SSH 用户名 |
| `ssh_key` | 是 | SSH 私钥路径 |
| `type` | 是 | 系统类型：`linux`, `windows`, `synology` |
| `enabled` | 否 | 是否启用，默认 true |
| `shutdown_delay` | 否 | SSH 远程关机命令延时（秒），默认 0 |
| `mac` | 否 | MAC 地址，设置后可用于 WOL 唤醒（仅 synology 类型） |
| `shutdown_cmd` | 否 | 自定义关机命令，覆盖 type 默认值 |

### 默认关机命令

| 类型 | 关机命令 |
|---|---|
| windows | `shutdown /s /t 5 /c "UPS battery low, shutdown by ups_control"` |
| synology | `sudo poweroff` |
| linux | `sudo poweroff` |
