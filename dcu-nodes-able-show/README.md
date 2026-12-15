# dcu-nodes-able-show

读取飞书 wiki 节点表，经 SSH（jump / direct）检测 DCU 算力与显存占用，输出空闲报告到对话，并可发飞书 IM。

## 目录

```text
dcu-nodes-able-show/
├── SKILL.md                 # Agent 完整流程（优先给 Cursor / Claude 读）
├── README.md                # 本说明
└── scripts/
    └── dcu_cli.py           # CLI 入口
```

## 依赖

| 依赖 | 说明 |
|---|---|
| Python 3 | 运行 CLI |
| `expect` + `ssh` + `scp` | SSH 检测（`run`）；Windows 原生无 expect，须在 WSL2 跑 `run` |
| 飞书凭证 + 对应权限 | 读节点表 + 发 IM；写入 `~/.dcu_nodes_creds` 即可，**不必新建自建应用**（已有可用 app_id/app_secret 及权限时直接复用） |
| 集群 SSH 凭据 | 同写入 `~/.dcu_nodes_creds`（jump / direct） |

## 快速开始

```bash
CLI="python3 /ABS/PATH/TO/dcu-nodes-able-show/scripts/dcu_cli.py"

$CLI doctor          # 检查依赖与配置
$CLI status          # 看 next_step=（飞书 / 集群 / 查节点）
$CLI precheck        # 列飞书 sheet（只需飞书凭据）
$CLI run ...         # SSH 检测并出报告（需 expect）
```

首次使用按 `SKILL.md` 顺序：确认飞书凭证与权限 → 集群配置 → 再查节点。飞书 IM 依赖的是已配置好的飞书凭证（及读表/发消息所需权限），不是必须再创建一个新应用。凭据写入 `~/.dcu_nodes_creds` 后持久化；jump 模式每次仍需 6 位 TOTP（不落盘）。

## 平台

| 平台 | 配置 / precheck | `run` SSH |
|---|---|---|
| Linux / macOS | ✅ | ✅ |
| Windows 原生 | ✅ | ❌（无 expect） |
| Windows WSL2 | ✅ | ✅（推荐） |

## 更多

完整 Agent 决策流、飞书权限、jump/direct 配置与排查见 [SKILL.md](./SKILL.md)。
