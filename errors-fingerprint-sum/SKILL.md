---
name: errors-fingerprint-sum
description: >-
  读飞书精度得分表报错行，对 server log 归类并按指纹跨模型聚合，生成 markdown
  导入飞书云盘；可选发汇总卡片。单 log 也可本地 classify。
  Use when the user asks for 报错指纹提取, 共同报错汇总, 指纹聚合,
  errors-fingerprint-sum, sum_common_errors, classify_server_log_errors,
  or Feishu eval error fingerprint / common error report.
---

# 报错指纹提取（errors-fingerprint-sum）

| 名称 | 含义 | 默认 |
|---|---|---|
| **得分表** | 报错行来源；可选回写 category / 关键报错 | [wiki 评测得分](https://kcnm6g5dkw5p.feishu.cn/wiki/FTy6w31rRi2042kkD7BcTgeZnfp) |
| **云盘根目录** | 导入文档目标 | [共同报错云盘](https://kcnm6g5dkw5p.feishu.cn/drive/folder/KxpFfR0SxlqH7AderQWcRonFnFc) |

职责拆分：

- `remote_log_fetch.py`：读飞书表、筛行、发现节点、SSH/本地取 log（`acquire_eval_logs` / `acquire_local_dir_logs`）
- `sum_common_errors.py`：classify、指纹汇总、写报告、云盘落盘 / `-wr-l` / 卡片

**子表**：`-sh` / `--sheet N`（**默认 1**）；也可用 `--url '...?sheet=TOKEN'`。

**硬约束**

- 执行完整 `$CLI`（无 `--discover`）**即写飞书云盘 docx**
- **本地目录模式**（`--local-logs DIR`）：只扫 DIR 下 `*.log`，**不读飞书表、不连远端**；与 `-wr-l` / `--discover` / `--login-host` / `--remote-log` / `--local-only` / `-ms` / `-ss` / `--ts` 互斥；仍用飞书凭据写云盘；`--log-tail-bytes` 限制本地读入体积
- **远程场景**必须遵守下方 **Agent 固定顺序**（先发现节点 → 问登录 IP → 再连集群查 log）
- `--write-list` / `-wr-l` / `--send-card` **仅**在用户明确要求时加（本地目录模式无表可回写，勿加 `-wr-l`）
- 新增报错类型只改 `scripts/classify_server_log_errors.py`
- 本 skill 自包含：本目录脚本 + `python3` + `expect`/`ssh` + `~/.dcu_nodes_creds`

## 统一入口

```bash
SKILL_DIR="$(cd "$(dirname '/ABS/PATH/TO/SKILL.md')" && pwd)"
CLI="$SKILL_DIR/run"
```

## 本地目录模式（不读表 / 不连集群）

用户已有本机 log 目录时，直接：

```bash
"$CLI" --local-logs /path/to/logs_dir
```

- 递归扫描目录下全部 `*.log`
- 不读得分表、不 SSH；仍用飞书凭据写云盘（框架/版本记为 `local` / 目录名）
- Agent **不要**再走 discover / 问登录 IP

## Agent 固定顺序（远程场景必须遵守）

远程 log 在共享盘上、且按集群登录机访问。Agent **不得**在未拿到用户确认的登录 IP 前直接跑完整拉取/汇总。

```text
1) 定筛选 → 2) --discover 扫节点 → 3) 询问登录 IP
→ 4) --login-host 直连建连 → 5) 拉 log + classify → 6) 写云盘/可选回写表/卡片
```

### 1. 确认筛选

- `-sh` / `--url`（含子表）
- 可选：`-ms` **或** `-ss`（互斥）、`--ts` / `--ts-to`

### 2. 发现节点（只读，不连远程）

```bash
"$CLI" --discover [同上筛选]
```

根据 stdout 的 `cluster=` / `nodes=` 汇总需要哪些集群。

### 3. 询问用户登录 IP（强制）

对每个需要的集群，问用户：**「能 SSH 登录、且能看到共享盘路径的 IP 是多少？」**

| 集群 key | 典型节点 | 网段提示 |
|---|---|---|
| `net_10_16` | `nmz*` / `bw*` / `kme*` | `10.16.1.x` |
| `net_811` | `m09r3n19` 等（`^[mg]\d{2}r\d{1,2}n\d{2}$`） | `10.211.9.x` |

- 用户给出的是 **登录机 IP**，不是拿表里节点名去 ssh
- 未回答齐所有集群 IP → **停止**，不要跑完整命令

### 4. 带 IP 直连并处理

```bash
"$CLI" --ts ... --login-host net_10_16=10.16.1.8 [--login-host net_811=10.211.9.x] ...
```

脚本会：先对每个集群 `ensure_session`（优先直连该 IP）→ 成功后再 `tail` 共享盘 log → 本地 classify → 写云盘。

直连失败才回退 jump（需 `--totp`）。账号密码来自 `~/.dcu_nodes_creds` 的 `targets`/`jumps`（可用 `defaults.last_cluster_name` 回退旧集群名条目）。

### 5. 可选收尾

- 用户要求回写表 → `-wr-l`
- 用户要求发卡片 → `--send-card`
- 把文档链接贴回对话

## 凭据

`~/.dcu_nodes_creds` 至少需要飞书 + 各集群登录 **user/password**（host 可由 `--login-host` 覆盖）：

```json
{
  "feishu": { "app_id": "cli_xxx", "app_secret": "xxx", "user_open_id": "ou_xxx" },
  "targets": {
    "net_10_16": { "host": "", "user": "xxx", "password": "xxx", "port": 22 },
    "net_811": { "host": "", "user": "xxx", "password": "xxx", "port": 22 }
  },
  "jumps": {
    "net_10_16": { "host": "jump-host", "user": "xxx", "password": "xxx", "port": 22 }
  },
  "defaults": { "last_cluster_name": "可选：旧凭据集群名回退" }
}
```

## CLI 参数

| 参数 | 含义 |
|---|---|
| `--discover` | 只读表，打印集群/节点/样例路径；不 SSH、不 classify、不写云盘 |
| `--login-host CLUSTER=IP` | 集群登录 IP（可重复）；远程拉 log **必填** |
| `--local-logs DIR` | 本地目录模式：递归读 `*.log`；不读表、不连集群 |
| `-sh N` | 子表序号，默认 1 |
| `--url` / `--folder` | 飞书表 / 云盘根目录 |
| `-ms` / `-ss` | 模型精确 / 系列筛选（互斥） |
| `--ts` / `--ts-to` | 时间窗（支持 `YYYYMMDD` 自动补秒） |
| `-wr-l` / `--write-list` | 回写 category + 关键报错（仅读表模式） |
| `--send-card` | 发飞书卡片 |
| `--local-only` | 仍读表，但禁止远程（只用表内本地路径） |
| `--remote-log` | 强制远程 |
| `--log-tail-bytes N` | 远程/本地 tail 字节，默认 5000000 |
| `--totp` | jump 回退用 TOTP |

### `-wr-l` 列规则

相对 **log时间戳** 列：`+3`=`category`，`+4`=`one_line_snippet(root_snippet)`（≤220）。

## 命令示例

```bash
# 本地目录（不读表 / 不连集群）
"$CLI" --local-logs /path/to/logs_dir

# 1) 发现
"$CLI" --url 'https://.../wiki/TOKEN?sheet=Z72DoZ' --ts 20261209 --discover

# 2) 用户确认 IP 后完整跑
"$CLI" --url 'https://.../wiki/TOKEN?sheet=Z72DoZ' --ts 20261209 \
  --login-host net_10_16=10.16.1.8

"$CLI" --login-host net_10_16=10.16.1.8 --login-host net_811=10.211.9.1 -wr-l
"$CLI" --help
```

## 不要做的事

- 用户给了本地 log 目录时：**不要**再走读表 / discover / 问登录 IP
- **不要**跳过询问登录 IP，直接完整跑远程汇总
- **不要**用表里的节点名当 SSH host（必须用用户给的登录 IP）
- 不要在用户未要求时加 `-wr-l` / `--send-card`
- 不要在远端部署 classify；识别只在本地
- 不要写死 K/L；相对 log时间戳定位
- 不要在 `test_py/yx_tools` 维护副本
