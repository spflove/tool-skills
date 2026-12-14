---
name: eval-fs-scores
description: >-
  只读飞书得分表（表1），按测试人员/模型/系列筛选后回填写入表（表2）的数据集与时间戳。
  Use when the user asks to sync Feishu eval scores, 回填精度得分, 同步得分表到写入表,
  eval-fs-scores, sync_fs_eval_scores, or fill humaneval/gpqa from Feishu sheets.
---

# eval-fs-scores

| 名称 | 含义 | 默认 |
|---|---|---|
| **表1 得分表** | 只读评测结果源 | [wiki 评测得分](https://kcnm6g5dkw5p.feishu.cn/wiki/FTy6w31rRi2042kkD7BcTgeZnfp) |
| **表2 写入表** | 回填目标 | 按表1 子表名在 [云盘根目录](https://kcnm6g5dkw5p.feishu.cn/drive/folder/AhsxfUWBalRmGIdJPpTcxUQRnee) 自动定位 |

**子表序号**

- `-sh1` / `--sheet1 N`：得分表第 N 个子表（**默认 1**）
- `-sh2` / `--sheet2 N`：写入表第 N 个子表；**不传**则优先按表1 子表名里的批次日期匹配，否则默认 **2**

表2 自动定位：

1. 读表1 当前子表名（如 `vllm0.28.1 -（1114）`）→ `vllm` + `0.28.1`
2. 云盘找含框架名的文件夹（如 `Vllm发版精度`）
3. 找「框架-版本」表格（如 `vllm-0.28.1`）
4. 选写入子表：`-sh2` 指定 / 日期匹配 / 默认第 2 个

**硬约束**

- 表1（得分表）**永远只读**
- 匹配不到模型、时间戳更旧、无可补空格 → **不改表2 该行**
- 本 skill 自包含：本目录脚本 + `python3` + `~/.dcu_nodes_creds`

## 统一入口

```bash
SKILL_DIR="$(cd "$(dirname '/ABS/PATH/TO/SKILL.md')" && pwd)"
CLI="$SKILL_DIR/run"
```

## Agent 流程

1. 定位 `$SKILL_DIR/run`
2. 问清必选筛（`-tps` / `-ms` / `-ss` 至少一；均可多值）
3. 可选 `-h`；可选 `-sh1` / `-sh2`
4. 先 dry-run，展示定位到的表1/表2
5. 确认后再 `-do`

### `-tps` 简称

`shipf`/`yx`→石鹏飞，`mss`→马赛赛，`gbj`→郭冰洁，`zhumc`→朱明翠，`huyq`→胡雅晴，`zhaozg`→赵自广，`wenrh`→温瑞华，`shantf`→单腾飞，`guoy`→郭祎，`lijh`→李嘉昊，`chenfd`→陈飞达，`all`/`全部`→全部非空人员。

## 命令示例

```bash
"$CLI" -tps shipf -h nmz -v
"$CLI" -sh1 1 -sh2 2 -tps mss -v
"$CLI" -sh1 2 -tps all -h bw -v          # 得分表第2个子表
"$CLI" --score-url 'https://.../wiki/TOKEN' -sh1 1 -tps mss -v
"$CLI" -do
"$CLI" --help
```

注意：`-h` 是硬件，不是 help。

## 回填规则摘要

| 情况 | 行为 |
|---|---|
| 无模型匹配 / 多模型歧义 | 跳过，不改表2 |
| 表2 `log时间戳` 空 | 写「硬件」列 + 按表头对齐的数据集列 + 时间戳列 |
| 表2 已有时间戳且得分表不更新 | 跳过 |
| 得分表非空数据集数 ≥ 表2 | 整列覆盖（同名数据集 + 时间戳 + 硬件） |
| 否则 | 只补表2 仍空的同名数据集格；不改已有时间戳 |

表头动态：以「log时间戳」为界解析数据集列，按规范化表头名（如 humaneval）对齐得分表→写入表；列增减无需改代码。

节点→硬件：`nmz*`→BW1100，`bw150*`→BW100，`bw*`→BW1000，`kme*`→K100_AI，`m09r3n01` 类→`811_BW1000`。

写入表2 时先设纯文本（`formatter=@`）再写字符串。

得分表报错行：仅回填短标识。同组（表2 模型匹配含 dtype + 同硬件）多行时按时间线**按数据集列合并**（有值覆盖、缺测列保留更早结果）；得分可带相邻报错（|Δrow|==1，有得分才写，标识进首个空列）；中间**纯报错**（无相邻得分）跳过，**最新**纯报错则覆盖写报错；更晚纯得分无报错则清掉先前报错标识，时间戳取最新有效更新。

## 不要做的事

- 不要写表1（得分表）
- 不要在用户未确认时 `-do`
- 不要手写重复飞书拉表逻辑
