---
name: dcu-nodes-able-show
description: 读取飞书 wiki 节点表，SSH 查 DCU 算力/显存占用，输出空闲报告到对话 + 飞书 IM
---

# dcu-nodes-able-show

读取飞书节点表 → SSH 检测 DCU 占用 → CSV 报告输出到对话 + 飞书 IM。

## 前置条件

| 依赖 | 用途 | 安装 |
|---|---|---|
| Python 3 | 运行 CLI | [python.org](https://www.python.org/) 或系统包管理器 |
| `expect` + `ssh` + `scp` | jump/direct SSH 检测（**仅 `run` 需要**） | 见 [平台支持](#平台支持-windows--linux) |
| 飞书企业自建应用 | 读节点表 + 发 IM | 见 [飞书配置引导](#飞书配置引导首次) |
| 集群 SSH 凭据 | 远程执行 hy-smi | 见 [集群配置引导](#集群配置引导首次) |

### 平台支持（Windows / Linux）

| 平台 | 飞书配置 / precheck / nodes | `run` SSH 检测 | 说明 |
|---|---|---|---|
| **Linux** | ✅ | ✅ | 推荐。`sudo apt install expect openssh-client`（Debian/Ubuntu）或 `yum install expect openssh-clients` |
| **macOS** | ✅ | ✅ | `brew install expect`（OpenSSH 系统自带） |
| **Windows 原生** | ✅ | ❌ | 无 `expect`，**不能 `run`**。可完成凭据配置、列 sheet、解析节点 |
| **Windows WSL2** | ✅ | ✅ | **推荐 Windows 用户用法**：在 WSL 内按 Linux 步骤安装 expect，在 WSL 终端跑 `$CLI` |

自检：

```bash
$CLI doctor
# 看 config_ready=（配置类命令）  run_ready=（能否 run）
```

缓存/session 文件目录（非 `/tmp` 硬编码，跨平台）：

- 默认：`$TMP/dcu_nodes_skill/`（Linux/macOS 多为 `/tmp/dcu_nodes_skill/`；Windows 为 `%TEMP%\dcu_nodes_skill\`）
- 可覆盖：`export DCU_STATE_DIR=/your/path`

---

## 权限配置（Cursor Agent）

```json
{
  "$schema": "https://opencode.ai/config.json",
  "permission": { "bash": "allow" }
}
```

## 统一入口

```bash
CLI="python3 .claude/skills/dcu-nodes-able-show/scripts/dcu_cli.py"
```

（agent 执行时若工作目录不在仓库根，请换成 `scripts/dcu_cli.py` 的绝对路径。）

---

## 新用户完整步骤（从零开始）

按顺序执行，**不要跳步**。每步完成后再进下一步。

| 步 | 命令 / 动作 | 成功标志 |
|---|---|---|
| 0 | `$CLI doctor`（可选）→ `$CLI status` | doctor 全 OK；看 `next_step=` |
| 1 | [飞书配置](#飞书配置引导首次)：`--set-feishu` → `--lookup-open-id`（或直填 open_id）→ `--test-feishu` | stderr 有 `TEST-FEISHU-OK`，飞书收到测试消息 |
| 2 | `$CLI status` | `feishu=ok`，`next_step=cluster_config` |
| 3 | [集群配置](#集群配置引导首次)：`precheck` 选 sheet → `--set-jump` 或 `--set-target` → `--set-default` → `--diagnose` | `cluster=ok`，`next_step=query_nodes` |
| 4 | 问用户要查哪些节点 → `nodes resolve` → `precheck <SHEET_ID>` → `run` | CSV 输出到对话 + 飞书（**Windows 须在 WSL 内 `run`**） |

**若飞书/集群同时 missing**：必须先完成步骤 1（飞书），再步骤 3（集群）。`precheck` 列 sheet 只需飞书凭据，不需要 SSH。

**stderr 出现 `FEISHU-PERM-HINT`**：把提示原样转告用户，引导去 [飞书开放平台](https://open.feishu.cn/app) 开通权限并发布版本（见 [权限不足排查](#飞书权限不足排查)）。

---

## Agent 决策流程（每次必做）

**第一步：查状态，决定问什么**

```bash
$CLI status
```

| `status` 输出 | Agent 行为 |
|---|---|
| `next_step=feishu_config` 或 `feishu=missing` | **仅首次**：走 [飞书配置引导](#飞书配置引导首次)（必须测通发消息） |
| `next_step=cluster_config` 或 `cluster=missing` | **仅首次**（或节点跨集群时）：走 [集群配置引导](#集群配置引导首次) |
| `next_step=query_nodes` 或 `feishu=ok` 且 `cluster=ok` | **不再问飞书/集群**，只问 [要查哪些节点](#再次使用仅问节点) |

**原则**：
1. 飞书凭据 + 集群 SSH 凭据 **各只收集一次**，写入 `~/.dcu_nodes_creds` 后持久化。
2. 再次使用时 **只问节点**；若节点不在上次集群的节点表中，再重新收集集群信息。
3. jump 模式每次运行仍需弹窗收 **6 位 TOTP**（不落盘）。

**Agent 严格遵守（2 条）**：

| 规则 | 说明 |
|---|---|
| **Windows 用户 `run` 必须在 WSL2 执行** | 原生 Windows 无 `expect`，不能 `run`。飞书配置 / `precheck` / `nodes` 可在 Windows 完成；**SSH 检测一律在 WSL 终端跑 `$CLI run ...`**。执行前用 `doctor` 确认 `run_ready=true`。 |
| **连接方式与凭据命令一致** | `--set-jump` 自动设 `connection_mode=jump`；`--set-target` 自动设 `connection_mode=direct`。用户选 jump 就只 `--set-jump`，选 direct 就只 `--set-target`，**不要混用**。换模式时重新执行对应的 set 命令。 |

---

## 飞书配置引导（首次）

目标：新用户 **一次配置完成**，并在飞书收到测试消息。

### 1. 创建飞书自建应用

1. 打开 [飞书开放平台](https://open.feishu.cn/app) → **创建企业自建应用**
2. 记下 **App ID**（`cli_` 开头）和 **App Secret**（凭证与基础信息页）

### 2. 开通并发布权限

在「权限管理」搜索并开通（缺一不可），然后 **创建版本并发布**：

| 权限 scope | 用途 |
|---|---|
| `sheets:spreadsheet:readonly` | 读取节点表 |
| `im:message` | 发送 IM 消息 |
| `im:message:send_as_bot` | 以应用身份发消息 |
| `contact:user.id:readonly` | 通过邮箱查 `open_id`（推荐） |

### 3. 获取接收消息的 `user_open_id`

任选一种（推荐邮箱查）：

**方式 A — 邮箱查 open_id（推荐）**

先只保存 App ID / Secret，再查 open_id：

```bash
# 一步保存（用户已有 open_id）：
$CLI creds --set-feishu <APP_ID> <APP_SECRET> <USER_OPEN_ID>

# 分步：先保存 app 凭据，再用邮箱查 open_id
$CLI creds --set-feishu <APP_ID> <APP_SECRET>
$CLI creds --lookup-open-id user@company.com
```

**方式 B — 用户直接提供 open_id**

`open_id` 以 `ou_` 开头，可从飞书管理后台或历史 bot 回调日志获取。

### 4. 确保能收到消息

1. 在飞书中 **搜索并打开该应用机器人**（或把机器人拉进会话）
2. 向机器人发一条任意消息（首次私聊有时需用户主动发起）
3. 运行测试发送：

```bash
$CLI creds --test-feishu
```

**成功标志**：stderr 出现 `TEST-FEISHU-OK`，且用户在飞书收到：
> ✅ DCU 节点检测 skill 飞书通知已配置成功...

若失败，根据 stderr 提示排查。出现 **`FEISHU-PERM-HINT`** 时，按 [权限不足排查](#飞书权限不足排查) 引导用户开通权限。

---

## 飞书权限不足排查

CLI 在权限/API 失败时会输出 **`FEISHU-PERM-HINT:`** 块，Agent 应**原文转告用户**并按下列步骤操作。

### 必须开通的 4 个 scope

| scope | 何时需要 |
|---|---|
| `sheets:spreadsheet:readonly` | `precheck` 列 sheet、读节点表 |
| `im:message` + `im:message:send_as_bot` | `--test-feishu`、`run` 发报告 |
| `contact:user.id:readonly` | `--lookup-open-id` 邮箱查 open_id |

### 开通步骤（每次缺权限都做）

1. 打开 [飞书开放平台](https://open.feishu.cn/app) → 你的自建应用
2. **权限管理** → 搜索上表 scope → 点击开通
3. **创建版本** → **发布** → 等待约 1 分钟生效
4. 重试失败的命令（如 `precheck` 或 `creds --test-feishu`）

### 常见错误对照

| 现象 / stderr | 原因 | 处理 |
|---|---|---|
| `FEISHU-PERM-HINT` + sheets scope | 未开通表格读权限或未发布 | 开通 `sheets:spreadsheet:readonly` 并发布 |
| `precheck` 列 sheet 失败 | 同上 | 同上 |
| `--lookup-open-id` 失败 | 未开通通讯录读权限 | 开通 `contact:user.id:readonly` 并发布 |
| `--test-feishu` / `run` 发消息失败 | IM 权限未开或未建会话 | 开通 `im:message` + `im:message:send_as_bot`；用户在飞书搜机器人并**先发一条消息** |
| `token 接口失败` + `FEISHU-HINT` | App ID / Secret 错误 | 开放平台 → 凭证与基础信息，核对后重新 `--set-feishu` |
| 权限已开仍失败 | 版本未发布 | 必须「创建版本 → 发布」，不是只保存权限 |

---

## 集群配置引导（首次 / 节点跨集群时）

当 `status` 显示 `cluster=missing`，或 [节点解析](#节点解析) 返回 `NEED_CLUSTER` 时执行。

### 1. 询问连接方式

弹窗问用户（只在这一步问一次，除非换集群）：

- **jump**：经跳板机（需每次 TOTP）→ 保存时用 `--set-jump`（**自动**设 `connection_mode=jump`）
- **direct**：内网直连（无 TOTP）→ 保存时用 `--set-target`（**自动**设 `connection_mode=direct`）

也可显式设置（通常不必，与 set-jump/set-target 保持一致即可）：

```bash
$CLI creds --set-mode jump    # 或 direct
```

### 2. 询问集群与 SSH 凭据

先跑预检拿 sheet 列表（需飞书已配好）：

```bash
$CLI precheck
```

根据输出让用户选集群（多个 sheet 时弹窗选一次），并收集：

| 模式 | 需收集 | 保存命令 |
|---|---|---|
| jump | 集群名、sheet_id、跳板机 host、[port]、user、password | `$CLI creds --set-jump "集群名" <SHEET_ID> <HOST> <USER> <PASSWORD> [PORT]` |
| direct | 集群名、sheet_id、直连 host（可留空用节点 IP）、user、password | `$CLI creds --set-target "集群名" <SHEET_ID> <HOST> <USER> <PASSWORD>` |

direct 模式 host 留空示例：`$CLI creds --set-target "集群名" FF0ObW '' <USER> <PASSWORD>`

**凭据复用**：jumps 与 targets 的 user/password **双向共享**——任一模式已输入过，另一模式只问 host。

保存默认集群（首次选集群时）：

```bash
$CLI creds --set-default cluster_name="集群显示名"
```

验证：

```bash
$CLI creds --diagnose   # 退出码 0 即齐
$CLI precheck           # 退出码 0 即齐（此步只需飞书凭据，SSH 凭据保存后再 diagnose）
```

### 3. 首次查询

集群凭据保存后 `status` 应显示 `feishu=ok`、`cluster=ok`、`next_step=query_nodes`，接着：

1. 问用户要查哪些节点（或留空查整组）
2. 有节点名：`nodes resolve <节点>` → `precheck <SHEET_ID>` → `run <mode> <SHEET_ID> <IP_LIST> [TOTP]`
3. 留空查整组：`nodes group [prefix]` → `run`（prefix 省略时用 `machine_type` 或最大组）

示例（direct、查 nmz2）：

```bash
$CLI nodes resolve nmz2
$CLI precheck FF0ObW          # resolve 输出里的 sheet_id
$CLI run FF0ObW 10.16.1.2     # mode 省略，读 defaults.connection_mode
```

示例（查整组 nmz）：

```bash
$CLI nodes group nmz           # 输出 ip_list=
$CLI run FF0ObW <ip_list>      # 或 run direct FF0ObW <ip_list>
```

`--set-jump` / `--set-target` 会自动写入 `last_sheet_id` 与 `connection_mode`，首次 resolve 无需额外配置。

---

## 再次使用：仅问节点

当 `status` 显示 `feishu=ok` 且 `cluster=ok`：

1. **不要**再问飞书 App ID/Secret/open_id
2. **不要**再问 jump/direct、用户名、密码（除非节点跨集群，见下）
3. **只问**：「要查询哪些节点？」（如 `nmz2`、`kme07,nmz05`，或留空查整组）

### 刷新 session（自动 / 手动）

`/tmp/dcu_session.sh` 存飞书 token（实际路径见 [平台支持](#平台支持-windows--linux) 中的 `state_dir`），重启或清理临时目录后会丢失。`nodes resolve` 与 `run` **会自动**在无 session 时跑 `precheck` 重建；也可手动先跑：

```bash
$CLI precheck    # 列 sheet + 写 session（可选，session 缺失时 CLI 会自动执行）
```

### 节点解析

```bash
$CLI nodes resolve nmz2 kme07
# 或指定 sheet：$CLI nodes resolve --sheet-id FF0ObW nmz2
```

| 退出码 | 含义 | Agent 行为 |
|---|---|---|
| 0 | 全部解析成功 | 用输出的 `ip_list` 继续 run |
| 1 | 无节点 / 无上次集群 | 走集群配置引导 |
| 2 | 有 `unknown` 节点 | 节点不在当前集群表 → 换集群、纠正拼写，或弹窗补 IP 后 resolve |
| 3 | 有 `ambiguous` 节点 | 查询太模糊（如 `nmz` 匹配多个）→ 展示 `ambiguous=` 候选，让用户精确输入（如 `nmz2`） |

解析成功后刷新节点表：

```bash
$CLI precheck <SHEET_ID>    # 输出里的 sheet_id
```

用户未指定节点时：

```bash
$CLI nodes group              # 用 defaults.machine_type，或 suggest 最大组
# 或
$CLI nodes group nmz          # 指定分组
$CLI run <SHEET_ID> <ip_list>
```

也可 `$CLI creds --set-default machine_type=nmz` 设定默认分组。

### 运行检测

连接模式由 `defaults.connection_mode` 决定（`--set-jump`→jump，`--set-target`→direct）；`run` 的 MODE 参数**可省略**。

**Windows**：必须在 **WSL2 终端**执行 `run`（见 [Agent 严格遵守](#agent-决策流程每次必做)）。

```bash
# mode 省略 → 读 defaults.connection_mode
$CLI run <SHEET_ID> <IP_LIST> [TOTP]

# jump：先弹窗收 6 位 TOTP
$CLI run jump <SHEET_ID> <IP_LIST> <TOTP>

# direct：无 TOTP
$CLI run direct <SHEET_ID> <IP_LIST>
```

用户未指定节点时，优先用 `nodes group`（见上）。

成功 run 后自动更新 `defaults.last_sheet_id` / `last_cluster_name`，供下次 `nodes resolve` 使用。

---

## 凭据文件 `~/.dcu_nodes_creds`

```json
{
  "feishu": {
    "app_id": "cli_xxx",
    "app_secret": "xxx",
    "user_open_id": "ou_xxx"
  },
  "defaults": {
    "cluster_name": "郑州【KME+BW+NMZ+K100】(主要研发资源)",
    "machine_type": "nmz",
    "connection_mode": "jump",
    "last_sheet_id": "FF0ObW",
    "last_cluster_name": "郑州【KME+BW+NMZ+K100】(主要研发资源)"
  },
  "jumps": {
    "集群名": { "sheet_id": "FF0ObW", "host": "x.x.x.x", "port": 22, "user": "user", "password": "xxx" }
  },
  "targets": {
    "集群名": { "sheet_id": "FF0ObW", "host": "", "user": "user", "password": "xxx", "port": 22 }
  }
}
```

---

## 弹窗清单（4 种）

| 触发条件 | 说明 |
|---|---|
| `status` → `feishu=missing` | 首次：飞书 App 配置 + 测试消息 |
| `status` → `cluster=missing` 或 `nodes resolve` → `NEED_CLUSTER` | 首次 / 换集群：jump/direct + SSH 凭据 |
| jump 模式每次 run | 6 位 TOTP（30s 过期，不落盘） |
| `nodes resolve` → `NEED_REFINE` 或 unknown 且用户坚持查该节点 | 弹窗补精确节点名或 IP |

**其它一律不弹**：集群名、机器类型、用户名密码在已配置后自动复用。

---

## 结果说明

CSV 报告同时输出到对话 + 飞书 IM（interactive 表格，失败回退纯文本）。

**列顺序**（飞书表格第一列为节点名称，第二列为 IP）：

| 节点名称 | IP | 显卡号 | 显存 | 计算 | 空闲 |
|---|---|---|---|---|---|
| nmz03 | 10.x.x.x | HCU[0] | … | … | 是/否 |

- **节点名称**：来自飞书节点表「主机名称」（如 `nmz03`）；映射不到时显示 `-`。
- **IP**：检测目标 IP，始终保留。
- **不可用节点**：连接失败 → 空闲列 `不可用`，保留在报告中（不被过滤）。

---

## 目录结构与脚本能力

```
scripts/
├── dcu_cli.py      # 统一入口（下表全部子命令）
├── dcu_check.sh    # expect SSH（jump/direct，由 run 调用）
└── check_dcu.py    # 远端 hy-smi 检测（由 dcu_check.sh 上传执行）
```

### CLI 子命令一览（SKILL 所需能力均已内置）

| 子命令 | 功能 | SKILL 阶段 |
|---|---|---|
| `doctor` | 检查 3 个脚本 + python3 + expect | 前置 / 排错 |
| `status` | feishu/cluster 状态 + `next_step=` | 每次入口 |
| `creds --set-feishu` 等 | 读写 `~/.dcu_nodes_creds` | 飞书 / 集群配置 |
| `creds --diagnose` | 凭据完整性 | 集群配置验证 |
| `creds --test-feishu` | 测试 IM 发送 | 飞书配置验证 |
| `precheck` | 列 sheet + 写 session（只需飞书） | 集群配置 |
| `precheck <SHEET_ID>` | 列节点分组 + 写 host_map | 查询前刷新 |
| `nodes resolve` | 节点名 → IP | 查询 |
| `nodes group` | 分组 → IP 列表 | 查整组 |
| `run [MODE] ...` | SSH 检测 + CSV + 飞书 | 执行检测 |

**无需**单独维护 `read_creds.py` / `precheck.sh` / `feishu_send_message.py` 等历史脚本，功能已全部合并进 `dcu_cli.py`。

### 配套脚本（自动调用）

| 脚本 | 能力 |
|---|---|
| `dcu_check.sh` | jump（TOTP+密码）/ direct SSH；scp 上传 `check_dcu.py` |
| `check_dcu.py` | 远端 `hy-smi -u` / `--showmemuse`；多节点并行 SSH |

---

## 退出码速查

| 命令 | 码 | 含义 |
|---|---|---|
| `status` | 0 | 状态已输出（含 `next_step=`） |
| `doctor` | 0 | 脚本与依赖齐全（见 `config_ready` / `run_ready`） |
| | 1 | 缺脚本或缺 python/ssh 等 |
| `precheck` | 0 | 全过 |
| | 1 | 飞书凭据缺 / creds 文件不存在 |
| | 2 | （保留，run 时 expect 未装） |
| | 3 | 飞书认证 / 拉子表失败 |
| | 4 | 列 sheet / 子表无有效列失败 |
| `creds --diagnose` | 0 | 凭据齐 |
| | 1 | 凭据缺 |
| | 2 | 文件不存在 |
| | 3 | JSON 损坏 |
| `creds --test-feishu` | 0 | 测试消息发送成功 |
| `nodes resolve` | 0 | 全部解析成功 |
| | 1 | 无集群记录 / 无节点 |
| | 2 | 有 unknown 节点（需换集群 / 补 IP） |
| | 3 | 有 ambiguous 节点（需更精确节点名） |
| `nodes group` | 0 | 输出 group + ip_list |
| | 1 | 无 sheet / 节点表空 / 未知分组 |
| `run` | 0 | 检测 + 发送成功 |
| | 1+ | 参数错误 / 检测失败 / 飞书发送失败 |
| | 2 | expect 未装 |
