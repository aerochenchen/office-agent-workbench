#!/usr/bin/env python3
"""Pull an installed Skill back into the workspace, or pack it for sharing.

Usage:
    python export.py <skill_id> --to-draft            # 拉回草稿区改（迭代用）
    python export.py <skill_id> --zip                 # 打成 工作成果/<skill-id>.zip（通用 Skill 包）
    python export.py <skill_id> --zip --with-fixtures # 连自测样例一起打包

同事或其他智能体拿到 zip 后，按各自的 Skill 安装方式导入即可。包内是通用 SKILL.md，不含文书通界面用的中文名。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

# The frozen sidecar runs scripts through runpy.run_path, which leaves sys.path
# untouched, so sibling modules are not importable without this.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from skill_common import (  # noqa: E402
    COPY_IGNORE,
    DRAFT_ROOT,
    parse_frontmatter,
    read_skill_md,
    skills_dir,
    text_files,
)

OUTPUT_REL = Path("工作成果")
SKIP_PARTS = {"__pycache__", ".git"}
SKIP_NAMES = {".DS_Store"}
# App-only UI field. Other agents share name + description; 文书通 keeps 中文名 locally.
PORTABLE_DROP_KEYS = ("display_name",)


def _portable_skill_text(text: str) -> str:
    """Rewrite SKILL.md to the shared Agent Skill frontmatter, preserving the body."""
    data, body = parse_frontmatter(text)
    for key in PORTABLE_DROP_KEYS:
        data.pop(key, None)
    try:
        import yaml
    except ImportError as e:  # pragma: no cover - pyyaml ships with the Runtime
        raise ValueError("导出技能包需要 pyyaml") from e
    dumped = yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False, default_flow_style=False
    ).strip()
    return f"---\n{dumped}\n---\n{body}"


def _check_skill_id(skill_id: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", skill_id):
        raise ValueError(f"不安全的技能 id：{skill_id}")


def to_draft(skill_id: str) -> dict[str, Any]:
    _check_skill_id(skill_id)
    src = skills_dir() / skill_id
    dest = DRAFT_ROOT / skill_id
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, ignore=COPY_IGNORE)
    data, _ = read_skill_md(dest)
    return {
        "ok": True,
        "skill_id": skill_id,
        "draft_dir": dest.as_posix(),
        "version": str(data.get("version") or ""),
        "files": text_files(dest),
        "next": "改完记得升 version、补「变更记录」，再跑 validate.py 与 install.py",
    }


def to_zip(skill_id: str, *, with_fixtures: bool) -> dict[str, Any]:
    _check_skill_id(skill_id)
    src = skills_dir() / skill_id
    OUTPUT_REL.mkdir(parents=True, exist_ok=True)
    # ASCII id, matching the directory name inside the zip. Chinese titles stay in 文书通.
    zip_path = OUTPUT_REL / f"{skill_id}.zip"

    packed: list[str] = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(src.rglob("*")):
            if not p.is_file() or p.name in SKIP_NAMES:
                continue
            rel = p.relative_to(src)
            if SKIP_PARTS & set(rel.parts) or p.suffix == ".pyc":
                continue
            if not with_fixtures and rel.parts and rel.parts[0] == "fixtures":
                continue
            arc = (Path(skill_id) / rel).as_posix()
            if rel.as_posix() == "SKILL.md":
                zf.writestr(arc, _portable_skill_text(p.read_text(encoding="utf-8")))
            else:
                zf.write(p, arcname=arc)
            packed.append(rel.as_posix())

    return {
        "ok": True,
        "skill_id": skill_id,
        "zip": zip_path.as_posix(),
        "size_kb": round(zip_path.stat().st_size / 1024, 1),
        "entries": len(packed),
        "files": packed,
        "next": "这是通用 Skill 包：根目录名与 name 一致。文书通点「导入技能」即可；"
        "其他支持 SKILL.md 的智能体也可直接安装。中文名和精简简介由文书通在安装时生成，不在包内。",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出已安装技能：拉回草稿区或打成分享包")
    parser.add_argument("skill_id", help="技能 id（技能目录名）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--to-draft", action="store_true", help="复制到工作区草稿区以便修改")
    mode.add_argument("--zip", action="store_true", help="打包到 工作成果/ 供分享")
    parser.add_argument("--with-fixtures", action="store_true", help="打包时带上 fixtures/")
    args = parser.parse_args(argv)

    src = skills_dir() / args.skill_id
    if not (src / "SKILL.md").is_file():
        print(f"ERROR: 技能未安装或缺少 SKILL.md：{args.skill_id}", file=sys.stderr)
        return 2

    try:
        result = to_draft(args.skill_id) if args.to_draft else to_zip(
            args.skill_id, with_fixtures=args.with_fixtures
        )
    except (ValueError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
