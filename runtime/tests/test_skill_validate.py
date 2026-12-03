from pathlib import Path

from office_agent.skill_validate import validate_skill_dir, validate_skill_text


def _write_skill(root: Path, body: str = "# Demo\n", **fm: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    for key, value in fm.items():
        if key == "permissions":
            lines.append("permissions:")
            for p in value.split(","):
                lines.append(f"  - {p.strip()}")
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    lines.append("")
    lines.append(body)
    (root / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return root


def test_validate_good_package(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "good-skill",
        name="good-skill",
        description="短描述",
        version="1.0.0",
        tier="light",
        display_name="好技能",
        permissions="workspace_read",
        body="# Demo\n\n## 何时\n用。\n\n## 步数预算\n3。\n",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is True
    assert result["errors"] == []


def test_validate_missing_required_fields(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "bad-skill",
        name="bad-skill",
        tier="light",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is False
    assert any("description" in e for e in result["errors"])


def test_validate_standard_package_without_app_fields(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "pdf",
        name="pdf",
        description="Extract text from PDF files when the user mentions PDFs.",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is True
    assert result["errors"] == []
    assert not any("display_name" in w for w in result["warnings"])


def test_validate_bad_tier_and_permissions(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "tier-skill",
        name="tier-skill",
        description="d",
        version="0.1.0",
        tier="mega",
        permissions="workspace_list,run_python",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is False
    assert any("tier=" in e for e in result["errors"])
    assert any("workspace_list" in e for e in result["errors"])


def test_validate_unsafe_name(tmp_path: Path):
    skill = tmp_path / "weird"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: ../escape\ndescription: d\nversion: 0.0.1\ntier: light\n---\n\n#\n",
        encoding="utf-8",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is False
    assert any("unsafe" in e for e in result["errors"])


def test_validate_long_description_is_warning(tmp_path: Path):
    long_desc = "x" * 1025
    skill = _write_skill(
        tmp_path / "long-desc",
        name="long-desc",
        description=long_desc,
        version="0.0.1",
        tier="light",
        display_name="长描述",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is True
    assert any("description" in w for w in result["warnings"])


def test_validate_missing_display_name_is_ok(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "no-display",
        name="no-display",
        description="d",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is True
    assert not any("display_name" in w for w in result["warnings"])


def test_validate_script_syntax_and_forbidden_import(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "scripted",
        name="scripted",
        description="d",
        version="0.0.1",
        tier="light",
        display_name="脚本",
        permissions="run_python",
    )
    scripts = skill / "scripts"
    scripts.mkdir()
    (scripts / "bad.py").write_text("def (\n", encoding="utf-8")
    (scripts / "net.py").write_text("import requests\nprint(1)\n", encoding="utf-8")
    result = validate_skill_dir(skill)
    assert result["ok"] is False
    assert any("syntax error" in e for e in result["errors"])
    assert any("requests" in e for e in result["errors"])


def test_validate_allows_openpyxl_and_future_rejects_pdf_stack(tmp_path: Path):
    """Runtime ships openpyxl; PDF/COM stacks stay outside the script sandbox."""
    ok_skill = _write_skill(
        tmp_path / "sheet-skill",
        name="sheet-skill",
        description="d",
        version="0.1.0",
        tier="light",
        display_name="表格",
        permissions="run_python",
    )
    scripts = ok_skill / "scripts"
    scripts.mkdir()
    (scripts / "build.py").write_text(
        "from __future__ import annotations\n"
        "from openpyxl import Workbook\n"
        "from openpyxl.styles import Font\n"
        "from openpyxl.worksheet.pagebreak import Break\n",
        encoding="utf-8",
    )
    ok = validate_skill_dir(ok_skill)
    assert ok["ok"] is True, ok["errors"]
    assert ok["errors"] == []

    bad_skill = _write_skill(
        tmp_path / "pdf-skill",
        name="pdf-skill",
        description="d",
        version="0.1.0",
        tier="light",
        display_name="导出",
        permissions="run_python",
    )
    bad_scripts = bad_skill / "scripts"
    bad_scripts.mkdir()
    (bad_scripts / "export.py").write_text(
        "import pymupdf\nimport fitz\nimport win32com.client\n",
        encoding="utf-8",
    )
    bad = validate_skill_dir(bad_skill)
    assert bad["ok"] is False
    joined = "\n".join(bad["errors"])
    assert "pymupdf" in joined
    assert "fitz" in joined
    assert "win32com" in joined


def test_validate_allows_sibling_script_import_only(tmp_path: Path):
    skill = _write_skill(
        tmp_path / "siblings",
        name="siblings",
        description="d",
        version="0.0.1",
        tier="light",
        display_name="同目录",
        permissions="run_python",
    )
    scripts = skill / "scripts"
    scripts.mkdir()
    (scripts / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (scripts / "main.py").write_text(
        "import helper\nimport requests\nprint(helper.VALUE)\n",
        encoding="utf-8",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is False
    assert any("requests" in e for e in result["errors"])
    assert not any("helper" in e for e in result["errors"])


def test_validate_missing_skill_md(tmp_path: Path):
    d = tmp_path / "empty"
    d.mkdir()
    result = validate_skill_dir(d)
    assert result["ok"] is False
    assert any("SKILL.md" in e for e in result["errors"])


def test_validate_skill_text_ok():
    text = (
        "---\nname: memo\ndescription: d\nversion: 0.1.0\ntier: light\n"
        "display_name: 备忘\n---\n\n#\n"
    )
    result = validate_skill_text(text, "memo")
    assert result["ok"] is True


def test_validate_ignores_temp_extract_dirname(tmp_path: Path):
    """Install staging dirs like _tmp_extract must not fail id checks."""
    skill = _write_skill(
        tmp_path / "_tmp_extract",
        name="my-exported-skill",
        description="短描述",
        version="1.0.0",
        tier="light",
        display_name="导出技能",
        permissions="workspace_read",
        body="# Demo\n\n## 何时\n用。\n\n## 步数预算\n3。\n",
    )
    result = validate_skill_dir(skill)
    assert result["ok"] is True
    assert result["errors"] == []


def test_propose_auto_fixes_leaves_portable_frontmatter():
    from office_agent.skill_validate import enrich_validation_with_autofix, propose_auto_fixes

    text = "---\nname: loose\ndescription: 外来包\n---\n\n# body\n"
    fixed, fixes = propose_auto_fixes(text, "loose")
    assert fixes == []
    assert fixed == text
    assert validate_skill_text(text, "loose")["ok"] is True

    original = validate_skill_text(text, "loose")
    enriched = enrich_validation_with_autofix(original, text=text, skill_id="loose")
    assert enriched["ok"] is True
    assert enriched["can_install_with_fixes"] is True
    assert enriched["auto_fixes"] == []


def test_propose_auto_fixes_skips_when_hard_errors_remain(tmp_path: Path):
    from office_agent.skill_validate import enrich_validation_with_autofix, propose_auto_fixes

    skill = _write_skill(
        tmp_path / "net-skill",
        name="net-skill",
        description="d",
    )
    scripts = skill / "scripts"
    scripts.mkdir()
    (scripts / "net.py").write_text("import requests\n", encoding="utf-8")
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    _, fixes = propose_auto_fixes(text, skill.name)
    assert fixes == []
    original = validate_skill_dir(skill)
    enriched = enrich_validation_with_autofix(
        original, text=text, skill_id=skill.name, skill_dir=skill
    )
    assert enriched["can_install_with_fixes"] is False
    assert any("requests" in e for e in enriched["errors"])
