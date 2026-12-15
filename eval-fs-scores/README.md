# eval-fs-scores

只读飞书精度得分表（表1），按测试人员 / 模型 / 系列筛选后，回填写入表（表2）的数据集列与时间戳。

## 目录

```text
eval-fs-scores/
├── SKILL.md                       # Agent 完整流程
├── README.md                      # 本说明
├── run                            # 统一入口（推荐）
└── scripts/
    └── sync_fs_eval_scores.py     # 同步 / dry-run / 写入逻辑
```

## 依赖

| 依赖 | 说明 |
|---|---|
| Python 3 | 运行脚本 |
| `~/.dcu_nodes_creds` | 飞书 `app_id` / `app_secret`（及可选 `user_open_id`） |

## 表约定

| 名称 | 含义 |
|---|---|
| **表1 得分表** | 只读评测结果源 |
| **表2 写入表** | 回填目标；默认按表1 子表名在云盘中自动定位框架/版本表格 |

- `-sh1` / `--sheet1 N`：得分表子表（默认 1）
- `-sh2` / `--sheet2 N`：写入表子表；不传则优先按批次日期匹配，否则默认 2

**硬约束：表1 永远只读。**

## 快速开始

```bash
CLI="/ABS/PATH/TO/eval-fs-scores/run"

# dry-run（默认）：展示定位到的表1/表2 与拟写入内容
"$CLI" -tps shipf -h nmz -v

# 确认后再真正写入
"$CLI" -tps shipf -h nmz -do
```

筛选项：`-tps` / `-ms` / `-ss` 至少一种（可多值）。注意：`-h` 是硬件筛选，不是 help。

## 回填摘要

- 匹配不到模型、时间戳更旧、无可补空格 → 不改表2 该行
- 表头以「log时间戳」为界动态解析数据集列，按规范化名对齐
- 节点→硬件：`nmz*`→BW1100，`bw150*`→BW100，`bw*`→BW1000，`kme*`→K100_AI，`m09r3n01` 类→`811_BW1000`

## 更多

Agent 流程、`-tps` 简称、详细回填与报错行规则见 [SKILL.md](./SKILL.md)。
