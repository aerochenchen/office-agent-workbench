# SKILL.md 规范

## 目录布局

```
<skill-id>/
  SKILL.md          # 必需，唯一必需项
  scripts/*.py      # 可选：确定性重活，由 run_skill_script 调用
  references/*.md   # 可选：细则手册，由 read_skill 按需读取
  templates/*       # 可选：产出模板
  fixtures/         # 可选：自测样例（会被 --zip 排除）
```

## 极易踩的三件事

1. **技能 id 来自 frontmatter 的 `name`，且必须与目录名逐字相同**。用小写字母、数字和连字符，1–64 位，如 `weekly-report-digest`。这是通用 Skill 的标识，Cursor、Claude 等智能体也认这一份。
2. **`description` 写给所有智能体**：第三人称说明做什么、何时用，不超过 1024 字。步骤细节放正文。文书通界面上的中文短名和精简简介不写进这个文件，安装时由应用自己生成。
3. **正文不会自动生效**。Agent 看到目录后必须先 `read_skill` 才拿到正文。所以正文第一段就要说清场景与边界，让 Agent 读完立刻知道该不该继续。

## Frontmatter 字段

与 [Agent Skills](https://agentskills.io) 对齐。其他智能体只要求 `name` 和 `description`；多出来的键它们会忽略，所以下面的文书通扩展可以留着，但不要用它们代替那两个字段。

| 字段 | 必填 | 说明 |
|------|------|------|
| `name` | 是 | 与目录名一致。小写字母、数字、连字符，1–64 位 |
| `description` | 是 | 做什么、何时用。不超过 1024 字 |
| `version` | 否 | 文书通扩展。有的话用 semver，迭代时再升 |
| `tier` | 否 | 文书通扩展。`light` 或 `heavy`；缺省按 light |
| `min_ram_gb` | heavy 时要写 | 内存建议，UI 会提示 |
| `permissions` | 建议 | 取值 `workspace_read` / `workspace_write` / `run_python` |
| `shared_scripts` | 可选 | 依赖的共享脚本逻辑名，如 `format_gongwen` |

不要写 `display_name`。中文名和精简简介存在文书通自己的 `skills_state.json` 里，导出分享包时也不会带上。

以下字段写了不报错，其他智能体同样会忽略：`category`、`trigger_phrases`、`target_file_type`、`required_tools`。`trigger_phrases` 仍适合当作「这个技能该被什么话触发」的备忘。

## 命名规范

- 目录名 / `name`：`^[a-z0-9]+(?:-[a-z0-9]+)*$`，最长 64，如 `weekly-report-digest`
- 中文名：不要写进技能包。装进文书通后，应用会生成 2–12 字的中文名和一句精简简介
- 分享包：`工作成果/<skill-id>.zip`，包内根目录就是 `<skill-id>/`，里面是通用 `SKILL.md`

## 正文该写什么

固化的是**判断力和纪律**，不是能被脚本替代的操作。每一步都标注执行者（脚本 / Agent）和预计步数，因为整轮工具步数有上限，超了任务会半途中断。

必备章节：何时用/何时不用、输入与产出（目录约定）、N 步纪律、步数预算、硬规则、变更记录。

正文控制在 8000 字符内。超了就把细则拆到 `references/`，让 Agent 需要时再 `read_skill` 读——这正是渐进式披露的用法。
