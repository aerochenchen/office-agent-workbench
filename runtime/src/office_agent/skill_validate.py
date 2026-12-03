"""Lightweight Skill package validation for Runtime install gating.

Ported from skill-builder's core error rules; does not import or require that Skill.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import yaml

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

ALLOWED_TIERS = frozenset({"light", "heavy"})
ALLOWED_PERMISSIONS = frozenset({"workspace_read", "workspace_write", "run_python"})
# Agent Skills: only name + description are required. version/tier/permissions are
# optional 文书通 extensions and must not block packages from other agents.
REQUIRED_FIELDS = ("name", "description")
MAX_DESCRIPTION_CHARS = 1024
STANDARD_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Capability allowlist. Anything else is rejected, including network and process modules.
# openpyxl is the runtime Excel library. pymupdf / win32com stay off this list:
# they are not shipped, and Excel COM cannot run inside the script sandbox.
ALLOWED_IMPORT_ROOTS = frozenset({
    "__future__",
    "argparse",
    "base64",
    "collections",
    "copy",
    "csv",
    "dataclasses",
    "datetime",
    "difflib",
    "docx",
    "enum",
    "functools",
    "hashlib",
    "html",
    "io",
    "itertools",
    "json",
    "math",
    "office_agent",
    "openpyxl",
    "os",
    "pathlib",
    "pptx",
    "random",
    "re",
    "shutil",
    "skill_common",
    "string",
    "sys",
    "tempfile",
    "textwrap",
    "time",
    "tokenize",
    "typing",
    "uuid",
    "validate",
    "xml",
    "yaml",
    "zipfile",
})
FORBIDDEN_IMPORT_ROOTS = frozenset({
    "aiohttp",
    "ctypes",
    "ftplib",
    "http",
    "httpx",
    "importlib",
    "multiprocessing",
    "requests",
    "smtplib",
    "socket",
    "ssl",
    "subprocess",
    "urllib",
    "winreg",
})


def _empty_result() -> dict[str, Any]:
    return {"ok": False, "errors": [], "warnings": []}


def _is_safe_id(value: str) -> bool:
    if not value or ".." in value or "/" in value or "\\" in value:
        return False
    return bool(SAFE_ID_RE.match(value))


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise ValueError("SKILL.md missing YAML frontmatter")
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        raise ValueError(f"SKILL.md YAML frontmatter unparseable: {e}") from e
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("SKILL.md frontmatter must be a mapping")
    return data, m.group(2)


def _check_frontmatter(
    data: dict[str, Any], skill_id: str
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    for field in REQUIRED_FIELDS:
        if not str(data.get(field) or "").strip():
            errors.append(f"frontmatter missing required field: {field}")

    if not _is_safe_id(skill_id):
        errors.append(
            f"skill id {skill_id!r} is unsafe (no path separators / '..'; "
            "use letters, digits, '_' or '-')"
        )

    name = str(data.get("name") or "").strip()
    if name and not _is_safe_id(name):
        errors.append(
            f"name={name!r} is unsafe (no path separators / '..'; "
            "use letters, digits, '_' or '-')"
        )
    elif name and (len(name) > 64 or not STANDARD_NAME_RE.match(name)):
        warnings.append(
            "name is not a portable skill id (lowercase letters, digits, hyphens, 1–64). "
            "Other agents may refuse to install it."
        )

    tier = str(data.get("tier") or "").strip()
    if tier and tier not in ALLOWED_TIERS:
        errors.append(f"tier={tier!r} invalid; must be light or heavy")

    perms = data.get("permissions") or []
    if perms is None:
        perms = []
    if not isinstance(perms, list):
        errors.append("permissions must be a list")
    else:
        for p in perms:
            if str(p) not in ALLOWED_PERMISSIONS:
                errors.append(
                    f"permissions contains unknown entry {p!r}; "
                    f"allowed: {sorted(ALLOWED_PERMISSIONS)}"
                )

    description = str(data.get("description") or "").strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        warnings.append(
            f"description is {len(description)} chars "
            f"(>{MAX_DESCRIPTION_CHARS}); keep it short for context injection"
        )

    return errors, warnings


def _check_body(body: str) -> list[str]:
    """Install gate stays format-only. Section layout is an authoring hint, not a portable requirement."""
    del body
    return []


def _import_error(root: str, name: str) -> str | None:
    if root in FORBIDDEN_IMPORT_ROOTS or root not in ALLOWED_IMPORT_ROOTS:
        return f"import not allowed: {name}"
    return None


def _scan_forbidden_imports(
    tree: ast.AST, *, extra_roots: frozenset[str] = frozenset()
) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in extra_roots and root not in FORBIDDEN_IMPORT_ROOTS:
                    continue
                msg = _import_error(root, alias.name)
                if msg:
                    found.append(msg)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in extra_roots and root not in FORBIDDEN_IMPORT_ROOTS:
                continue
            msg = _import_error(root, node.module)
            if msg:
                found.append(msg)
    return sorted(set(found))


def _check_scripts(skill_dir: Path) -> list[str]:
    errors: list[str] = []
    scripts_dir = skill_dir / "scripts"
    if not scripts_dir.is_dir():
        return errors
    # A script may import another script in the same directory. Those files
    # are scanned on their own, so this does not open a path to new libraries.
    local_roots = frozenset(path.stem for path in scripts_dir.glob("*.py"))
    for script in sorted(scripts_dir.glob("*.py")):
        rel = script.relative_to(skill_dir).as_posix()
        source = script.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=str(script))
        except SyntaxError as e:
            errors.append(f"{rel} syntax error: line {e.lineno} {e.msg}")
            continue
        errors.extend(
            f"{rel}: {msg}"
            for msg in _scan_forbidden_imports(tree, extra_roots=local_roots)
        )
    return errors


def validate_skill_dir(skill_dir: Path) -> dict[str, Any]:
    """Validate a Skill directory. Returns {ok, errors, warnings}."""
    result = _empty_result()
    skill_dir = Path(skill_dir)
    if not skill_dir.is_dir():
        result["errors"].append(f"not a directory: {skill_dir}")
        return result

    md = skill_dir / "SKILL.md"
    if not md.is_file():
        result["errors"].append("SKILL.md not found")
        return result

    try:
        data, body = _parse_frontmatter(md.read_text(encoding="utf-8"))
    except ValueError as e:
        result["errors"].append(str(e))
        return result

    # Prefer frontmatter name so temp extract dirs (e.g. _tmp_extract) are not
    # treated as the skill id. Directory name is only a fallback.
    frontmatter_name = str(data.get("name") or "").strip()
    skill_id = frontmatter_name or skill_dir.name
    fm_errors, fm_warnings = _check_frontmatter(data, skill_id)
    result["errors"] = fm_errors + _check_scripts(skill_dir)
    result["warnings"] = fm_warnings + _check_body(body)
    result["ok"] = not result["errors"]
    return result


def validate_skill_text(text: str, skill_id: str) -> dict[str, Any]:
    """Validate a standalone SKILL.md body (no scripts tree)."""
    result = _empty_result()
    try:
        data, body = _parse_frontmatter(text)
    except ValueError as e:
        result["errors"].append(str(e))
        return result
    fm_errors, fm_warnings = _check_frontmatter(data, skill_id)
    result["errors"] = fm_errors
    result["warnings"] = fm_warnings + _check_body(body)
    result["ok"] = not result["errors"]
    return result


def propose_auto_fixes(text: str, skill_id: str) -> tuple[str, list[str]]:
    """Return (text, fixes). Portable skills are not rewritten to add 文书通 fields.

    name and description are required and cannot be invented. version, tier, and
    the Chinese display name stay out of the package: the app stores 中文名 and
    精简简介 beside the skill, and other agents keep the original SKILL.md.
    """
    del skill_id
    return text, []


def _validation_after_frontmatter_fix(
    skill_id: str,
    fixed_text: str,
    *,
    skill_dir: Path | None = None,
) -> dict[str, Any]:
    result = _empty_result()
    try:
        data, body = _parse_frontmatter(fixed_text)
    except ValueError as e:
        result["errors"].append(str(e))
        return result
    fm_errors, fm_warnings = _check_frontmatter(data, skill_id)
    script_errors = _check_scripts(skill_dir) if skill_dir is not None else []
    result["errors"] = fm_errors + script_errors
    result["warnings"] = fm_warnings + _check_body(body)
    result["ok"] = not result["errors"]
    return result


def enrich_validation_with_autofix(
    validation: dict[str, Any],
    *,
    text: str,
    skill_id: str,
    skill_dir: Path | None = None,
) -> dict[str, Any]:
    """Attach auto_fixes / can_install_with_fixes to a validation payload."""
    fixed_text, fixes = propose_auto_fixes(text, skill_id)
    if not fixes:
        return {
            **validation,
            "auto_fixes": [],
            "can_install_with_fixes": bool(validation.get("ok")),
        }
    after = _validation_after_frontmatter_fix(
        skill_id, fixed_text, skill_dir=skill_dir
    )
    return {
        **validation,
        "auto_fixes": fixes,
        "can_install_with_fixes": bool(after.get("ok")),
        "validation_after_fixes": {
            "ok": bool(after.get("ok")),
            "errors": list(after.get("errors") or []),
            "warnings": list(after.get("warnings") or []),
        },
    }
