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

## 使用方式

- 将某个 Skill 目录复制到 `~/.cursor/skills/<skill-name>/`（个人全局），或项目下的 `.cursor/skills/<skill-name>/` / `.claude/skills/<skill-name>/`
- 也可按需用 git submodule / sparse-checkout 只拉取需要的 Skill

## 约定

- Skill 目录名使用小写字母、数字与连字符（与 `SKILL.md` 里 `name` 字段一致）
- 每个 Skill 必须有 YAML frontmatter：`name`、`description`
