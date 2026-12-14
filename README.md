# tool-skills

Cursor / Claude Agent Skills 集合仓库。每个 Skill 一个独立目录，目录内需包含 `SKILL.md`。

## 目录结构

```text
tool-skills/
├── README.md
└── <skill-name>/
    ├── SKILL.md          # 必需
    ├── reference.md      # 可选
    ├── examples.md       # 可选
    └── scripts/          # 可选
```

## Skills

| Skill | 说明 |
|-------|------|
| `dcu-nodes-able-show` | 读取飞书 wiki 节点表，SSH 查 DCU 算力/显存占用，输出空闲报告 |
| `errors-fingerprint-sum` | 飞书精度得分表报错行归类与指纹聚合，生成 markdown 报告 |
| `eval-fs-scores` | 同步飞书精度得分表到写入表（回填数据集与时间戳） |

## 使用方式

- 将某个 Skill 目录复制到 `~/.cursor/skills/<skill-name>/`（个人全局），或项目下的 `.cursor/skills/<skill-name>/` / `.claude/skills/<skill-name>/`
- 也可按需用 git submodule / sparse-checkout 只拉取需要的 Skill

## 约定

- Skill 目录名使用小写字母、数字与连字符（与 `SKILL.md` 里 `name` 字段一致）
- 每个 Skill 必须有 YAML frontmatter：`name`、`description`
