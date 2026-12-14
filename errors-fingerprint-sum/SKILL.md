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

流程：读表/筛行 → `classify_server_log_path`（单 log 归类+指纹）→ 按指纹跨模型聚合 → 拼 markdown → 写云盘；可选 `--write-list` / `-wr-l` 回写得分表。

**子表**：`-sh` / `--sheet N`（**默认 1**）。

**硬约束**

- 执行 `$CLI` **即写飞书云盘 docx**（无 dry-run）
- `--write-list` / `-wr-l` / `--send-card` **仅**在用户明确要求时加
- 新增报错类型只改 `scripts/classify_server_log_errors.py`，不要改 sum 编排逻辑去硬编码类型
- 本 skill 自包含：本目录脚本 + `python3` + `~/.dcu_nodes_creds`

## 统一入口

```bash
SKILL_DIR="$(cd "$(dirname '/ABS/PATH/TO/SKILL.md')" && pwd)"
CLI="$SKILL_DIR/run"
```

## 凭据

`~/.dcu_nodes_creds`：

```json
{
  "feishu": {
    "app_id": "cli_xxx",
    "app_secret": "xxx",
    "user_open_id": "ou_xxx"
  }
}
```

发卡片也可用环境变量 `FEISHU_USER_OPEN_ID`。

## Agent 流程

1. 定位 `$SKILL_DIR/run`
2. 确认筛选项：`-sh`（默认 1）；可选 `-ms` / `-ss` / `--ts` / `--ts-to` / `--url` / `--folder`
3. 告知用户将导入云盘文档后执行 `$CLI ...`
4. 仅当用户要求回写表格时加 `--write-list` / `-wr-l`
5. 仅当用户要求发卡片时加 `--send-card`
6. 把 stdout 中的文档链接（及回写列提示）贴回对话

### CLI 参数

| 参数 | 含义 |
|---|---|
| `-sh N` | 子表序号，默认 1 |
| `--url` | 飞书 wiki/表格链接 |
| `--folder` | 云盘根目录链接 |
| `-ms` | 按模型筛选（可重复/逗号分隔） |
| `-ss` | 按系列筛选（可重复/逗号分隔） |
| `--ts` | 时间起点 `YYYYMMDD_HHMM[SS]`（缺秒=00）；可单独用表示到现在 |
| `--ts-to` | 时间终点（缺秒=59） |
| `--write-list` / `-wr-l` | 回写得分表：log时间戳列+3=`category`，+4=`关键报错`（单行 ≤220） |
| `--send-card` | 导入后发飞书汇总卡片 |

### `--write-list` / `-wr-l` 列规则

锚定表头 **log时间戳** 列（不写死字母）：

| 相对列 | 写入 |
|---|---|
| `ts_col + 3` | `category` |
| `ts_col + 4` | `one_line_snippet(root_snippet)`，上限 220（与卡片一致） |

仅回写本轮 classify **成功**的行；表头对应格为空时自动补 `category` / `关键报错`。未定位到 log时间戳列则报错退出。

## 命令示例

```bash
"$CLI"
"$CLI" -sh 2
"$CLI" -ms DeepSeek-R1 -ss qwen
"$CLI" --ts 20251114_1013
"$CLI" --ts 20251114_0000 --ts-to 20251114_2359
"$CLI" --write-list
"$CLI" -wr-l
"$CLI" --ts 20261116_0110 --ts-to 20261117_0110 -wr-l --send-card
"$CLI" --help
```

## 单 log 调试（不经 run）

```bash
python3 "$SKILL_DIR/scripts/classify_server_log_errors.py" path/to/a_server.log
python3 "$SKILL_DIR/scripts/classify_server_log_errors.py" --dir /path/to/logs
python3 "$SKILL_DIR/scripts/classify_server_log_errors.py" --dir /path/to/logs --json
```

## 不要做的事

- 不要在 `test_py/yx_tools` 再维护本 skill 脚本副本
- 不要在用户未要求时加 `--write-list` / `-wr-l` 或 `--send-card`
- 不要手写重复飞书拉表/指纹聚合逻辑
- 不要把报错类型识别逻辑加进 `sum_common_errors.py`
- 不要写死 K/L 列字母；必须相对 log时间戳定位
