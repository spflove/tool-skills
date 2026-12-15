# errors-fingerprint-sum（报错指纹提取）

读飞书精度得分表中的报错行，对 server log 做语义归类与指纹聚合，生成 markdown 并导入飞书云盘；也可只扫本地 log 目录。可选回写表、发汇总卡片。

## 目录

```text
errors-fingerprint-sum/
├── SKILL.md                          # Agent 完整流程
├── README.md                         # 本说明
├── run                               # 统一入口（推荐）
└── scripts/
    ├── sum_common_errors.py          # classify → 汇总 → 云盘 / 回写 / 卡片
    ├── remote_log_fetch.py           # 读表 / 发现节点 / 远程或本地取 log
    ├── remote_log_ssh.expect         # SSH ControlMaster（密码 / TOTP）
    └── classify_server_log_errors.py # 报错类型识别（新增类型只改这里）
```

## 依赖

| 依赖 | 说明 |
|---|---|
| Python 3 | 运行脚本 |
| `expect` + `ssh` | 远程拉共享盘 log |
| `~/.dcu_nodes_creds` | 飞书凭据；远程场景还需集群 `targets` / `jumps` |

## 快速开始

```bash
CLI="/ABS/PATH/TO/errors-fingerprint-sum/run"

# 本地目录：不读表、不连集群（仍写云盘）
"$CLI" --local-logs /path/to/logs_dir

# 远程：先发现节点，再带登录 IP 完整跑
"$CLI" --ts 20261209 --discover
"$CLI" --ts 20261209 --login-host net_10_16=10.16.1.8
```

完整执行（无 `--discover`）会写入飞书云盘 docx。`-wr-l` / `--send-card` 仅在明确要求时使用。

## 两种取 log 路径

| 模式 | 行为 |
|---|---|
| **远程（默认流程）** | 读得分表 → `--discover` → 用户确认 `--login-host` → SSH 拉 log → classify → 云盘 |
| **`--local-logs DIR`** | 递归读 `*.log`；不读表、不 SSH；与 discover / login-host / `-wr-l` / `-ms` / `-ss` / `--ts` 等互斥 |

集群路由：`nmz*` / `bw*` / `kme*` → `net_10_16`；`^[mg]\d{2}r\d{1,2}n\d{2}$` → `net_811`。

## 更多

筛选参数、凭据 JSON、`-wr-l` 列规则与 Agent 禁令见 [SKILL.md](./SKILL.md)。
