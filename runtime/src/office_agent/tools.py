from __future__ import annotations

import base64
import io
import os
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from office_agent.audit import AuditLog
from office_agent.doc_io import extract_file
from office_agent.mcp_client import WENDA_PREFIX, WendaLink, call_wenda
from office_agent.paths import app_data_dir
from office_agent.plan_store import (
    PLAN_HTML_REL,
    PLAN_REL,
    PlanValidationError,
    apply_step_update,
    load_plan,
    render_plan_html,
    save_plan,
    set_plan_approval,
    set_plan_status,
)
from office_agent.script_policy import assert_argv_within_roots, build_script_env
from office_agent.script_sandbox import (
    SCRIPT_TIMEOUT_SEC,
    preexec_isolate,
    sandbox_available,
    truncate_output,
    wrap_isolated_cmd,
)
from office_agent.permissions import (
    GATED_TOOLS,
    NeedsInteractivePermission,
    PermissionDenied,
    PermissionGate,
)
from office_agent.skills import SkillRegistry, parse_skill_md
from office_agent.workspace import (
    AGENT_OUTPUT_REL,
    AGENT_WORK_REL,
    DELIVERABLE_SUFFIXES,
    SandboxError,
    Workspace,
)
from office_agent.xlsx_check import xlsx_package_errors


class ToolError(ValueError):
    pass


def list_shared_script_names(app_data: Path | None = None) -> list[str]:
    """Installed shared-script logical names (no .py), sorted."""
    root = Path(app_data or app_data_dir()) / "shared-scripts"
    if not root.is_dir():
        return []
    names: list[str] = []
    for path in sorted(root.glob("*.py")):
        if not path.is_file() or path.name.startswith("_"):
            continue
        names.append(path.stem)
    return names


def script_jail_roots(
    workspace_root: Path,
    app_data: Path,
    extra: list[Path] | None = None,
) -> list[Path]:
    """Allowed filesystem roots for script subprocesses.

    The app data root itself is excluded so scripts cannot read config.json.
    """
    roots: list[Path] = []
    seen: set[Path] = set()
    candidates = [
        Path(workspace_root).resolve(),
        (Path(app_data) / "skills").resolve(),
        (Path(app_data) / "shared-scripts").resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]
    if extra:
        candidates.extend(Path(p).resolve() for p in extra)
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        roots.append(path)
    return roots


def script_write_roots(workspace_root: Path, app_data: Path, script_home: Path) -> list[Path]:
    """Directories a script may write. The app data root itself is not included.

    skills_state.json is the one file outside those directories that skill
    install must update. config.json stays outside this list.
    """
    data = Path(app_data)
    state = data / "skills_state.json"
    if not state.exists():
        state.write_text('{"enabled":{}}\n', encoding="utf-8")
    roots = [
        Path(workspace_root),
        Path(script_home),
        data / "skills",
        data / "shared-scripts",
        state,
    ]
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in roots:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


# Files an installed Skill may expose to the agent via read_skill.
SKILL_TEXT_SUFFIXES = frozenset(
    {".md", ".txt", ".json", ".py", ".yaml", ".yml", ".csv", ".tmpl"}
)
MAX_SKILL_FILE_BYTES = 64 * 1024
MAX_SKILL_FILE_ENTRIES = 60


def _normalize_rel(rel: str) -> str:
    normalized = rel.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def relocate_write_path(rel: str) -> str:
    """Route agent writes: root .py → work/; root deliverables → 工作成果/."""
    normalized = _normalize_rel(rel)
    if normalized.startswith(f"{AGENT_WORK_REL}/") or normalized == AGENT_WORK_REL:
        return normalized
    if normalized.startswith(f"{AGENT_OUTPUT_REL}/") or normalized == AGENT_OUTPUT_REL:
        return normalized
    path = Path(normalized)
    if ".." in path.parts:
        return normalized
    if len(path.parts) != 1:
        return normalized
    suffix = path.suffix.lower()
    if suffix == ".py":
        return f"{AGENT_WORK_REL}/{path.name}"
    if suffix in DELIVERABLE_SUFFIXES:
        return f"{AGENT_OUTPUT_REL}/{path.name}"
    return normalized


# Back-compat alias used by older tests/imports
_relocate_process_path = relocate_write_path


_LOOK_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _load_look_bytes(
    path: Path,
    *,
    page: int | None,
    slide: int | None,
    index: int,
) -> tuple[bytes, str, str]:
    suffix = path.suffix.lower()
    if suffix in _LOOK_MIME:
        return path.read_bytes(), _LOOK_MIME[suffix], path.name
    if suffix == ".pdf":
        if page is None or page < 1:
            raise ValueError("查看 PDF 需要指定页码")
        from office_agent.doc_io import _pdf_render_page_image

        image = _pdf_render_page_image(path, page - 1)
        if image is None:
            raise ValueError("这一页无法导出成图片")
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue(), "image/png", f"{path.name} 第{page}页"
    if suffix == ".pptx":
        if slide is None or slide < 1:
            raise ValueError("查看 PPT 需要指定页码")
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE

        prs = Presentation(str(path))
        slides = list(prs.slides)
        if slide > len(slides):
            raise ValueError("页码超出演示文稿")
        pictures = [
            shape
            for shape in slides[slide - 1].shapes
            if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.PICTURE
        ]
        if index < 1 or index > len(pictures):
            raise ValueError("这一页没有可导出的图片")
        image = pictures[index - 1].image
        mime = image.content_type or "image/png"
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError("这一页的图不是 PNG、JPG 或 WEBP，未能查看")
        return image.blob, mime, f"{path.name} 第{slide}页"
    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            names = sorted(
                name
                for name in archive.namelist()
                if name.startswith("word/media/")
                and Path(name).suffix.lower() in _LOOK_MIME
            )
        if index < 1 or index > len(names):
            raise ValueError("文档里没有可查看的图片")
        with zipfile.ZipFile(path) as archive:
            raw = archive.read(names[index - 1])
        mime = _LOOK_MIME[Path(names[index - 1]).suffix.lower()]
        return raw, mime, f"{path.name} 第{index}张图"
    raise ValueError("只能查看 PNG、JPG、WEBP，或 Word、PDF、PPT 中的图")


def _wenda_audit_args(args: dict) -> dict:
    """Keep the query shape; never persist retrieved library text or a token."""
    safe: dict = {}
    for key, value in dict(args or {}).items():
        if key in {"token", "authorization", "api_key", "content", "text"}:
            continue
        if isinstance(value, str) and len(value) > 200:
            safe[key] = value[:200]
        else:
            safe[key] = value
    return safe


class ToolExecutor:
    def __init__(
        self,
        workspace: Workspace | None,
        skills: SkillRegistry,
        *,
        permission_mode: str = "standard",
        audit: AuditLog | None = None,
        turn_id: str | None = None,
        session_id: str | None = None,
        python_bin: str | None = None,
        gate: PermissionGate | None = None,
        attached_paths: list[str] | None = None,
        allow_workspace_scripts: bool = False,
        require_script_sandbox: bool = False,
        destination_host: str = "",
        wenda_link: WendaLink | None = None,
    ) -> None:
        self.workspace = workspace
        self.wenda_link = wenda_link if wenda_link is not None and wenda_link.state == "ready" else None
        self.skills = skills
        self.permission_mode = permission_mode
        self.audit = audit
        self.turn_id = turn_id
        self.session_id = session_id
        self.python_bin = python_bin or sys.executable
        self._app_data = app_data_dir()
        self.allow_workspace_scripts = allow_workspace_scripts
        self.require_script_sandbox = require_script_sandbox
        self.destination_host = destination_host
        if gate is not None:
            self.gate = gate
        else:
            # Fail-closed: tests that need auto-allow must pass a gate or use trust mode.
            self.gate = PermissionGate(permission_mode, destination_host=destination_host)
            self.gate.set_auto(False)
        if destination_host and not self.gate.destination_host:
            self.gate.destination_host = destination_host
        for rel in attached_paths or []:
            self.gate.allow_read_path(rel)
        self.pending_looks: list[dict[str, str]] = []
        self.looks_used = 0
        self.block_looks = False

    def wenda_schemas(self) -> list[dict]:
        if self.wenda_link is None:
            return []
        return self.wenda_link.schemas()

    def execute(self, name: str, args: dict) -> dict:
        if name.startswith(WENDA_PREFIX):
            return self._wenda_call(name, args)
        if self.workspace is None:
            result = {"ok": False, "error": "请先打开文件夹"}
            self._audit(name, args, False, result["error"])
            return result
        handlers = {
            "workspace_list": self._workspace_list,
            "workspace_read": self._workspace_read,
            "workspace_write": self._workspace_write,
            "workspace_extract": self._workspace_extract,
            "workspace_look": self._workspace_look,
            "run_workspace_script": self._run_workspace_script,
            "read_skill": self._read_skill,
            "run_skill_script": self._run_skill_script,
            "run_shared_script": self._run_shared_script,
            "plan_get": self._plan_get,
            "plan_create": self._plan_create,
            "plan_update_step": self._plan_update_step,
            "plan_set_status": self._plan_set_status,
            "plan_set_approval": self._plan_set_approval,
            "ask_user": self._ask_user,
            "finish": self._finish,
        }
        if name not in handlers:
            result: dict = {"ok": False, "error": f"unknown tool: {name}"}
            self._audit(name, args, False, str(result.get("error", "")))
            return result

        try:
            self._enforce_skill_permissions(name, args)
            if name == "run_workspace_script" and not self.allow_workspace_scripts:
                raise PermissionDenied("workspace scripts are disabled")
            if self.gate is not None and name in GATED_TOOLS:
                self.gate.check(name, args)
            result = handlers[name](args)
            ok = bool(result.get("ok", True))
            detail = str(
                result.get("error") or result.get("reason") or result.get("stderr") or ""
            )[:500]
            code = result.get("error_code")
            error_code = code if isinstance(code, str) and code else None
            self._audit(name, args, ok, detail, error_code=error_code)
            return result
        except NeedsInteractivePermission:
            raise
        except PermissionDenied as e:
            msg = str(e).lower()
            if "workspace scripts are disabled" in msg or (
                "disabled" in msg and "script" in msg
            ):
                code = "workspace_scripts_disabled"
            else:
                code = "permission_denied"
            result = {"ok": False, "error": f"permission denied: {e}"}
            self._audit(name, args, False, str(result["error"])[:500], error_code=code)
            return result
        except (SandboxError, ToolError) as e:
            msg = str(e)
            lower = msg.lower()
            code = None
            if any(token in lower for token in ("outside", "escape", "jail")):
                code = "sandbox_escape_blocked"
            result = {"ok": False, "error": msg}
            self._audit(name, args, False, msg[:500], error_code=code)
            return result
        except Exception as e:
            result = {"ok": False, "error": f"tool failed: {e}"}
            self._audit(name, args, False, str(e)[:500])
            return result

    def _wenda_call(self, name: str, args: dict) -> dict:
        """开关打开即授权，不走逐次确认。审计不记令牌和资料正文。"""
        link = self.wenda_link
        remote = link.remote_name(name) if link is not None else None
        if not remote:
            result = {"ok": False, "error": "问答通没有这个工具"}
            self._audit(name, _wenda_audit_args(args), False, result["error"])
            return result
        result = call_wenda(remote, args)
        detail = "" if result.get("ok") else str(result.get("error") or "")[:200]
        self._audit(name, _wenda_audit_args(args), bool(result.get("ok")), detail)
        return result

    def _skill_meta_for(self, skill_id: str):
        for meta in self.skills.scan():
            if meta.id == skill_id:
                return meta
        try:
            skill_dir = self._skill_dir(skill_id)
        except ToolError:
            return None
        md = skill_dir / "SKILL.md"
        if not md.is_file():
            return None
        return parse_skill_md(md.read_text(encoding="utf-8"), skill_dir)

    def _enforce_skill_permissions(self, name: str, args: dict) -> None:
        """Skill frontmatter ACL. Empty permissions list = legacy compat (mode gate only)."""
        if name == "run_skill_script":
            skill_id = str(args.get("skill_id") or "")
            meta = self._skill_meta_for(skill_id)
            if meta is not None and meta.permissions and "run_python" not in meta.permissions:
                raise PermissionDenied(
                    f"skill {skill_id} missing run_python in permissions"
                )
            return

        if name == "run_shared_script":
            script_name = str(args.get("name") or "")
            for meta in self.skills.scan():
                if script_name not in (meta.shared_scripts or []):
                    continue
                if meta.permissions and "run_python" not in meta.permissions:
                    raise PermissionDenied(
                        f"skill {meta.id} missing run_python in permissions"
                    )
            return

        if name == "workspace_write":
            # No skill_id on bare writes; skill ACL applies when skill_id is provided.
            skill_id = args.get("skill_id")
            if not skill_id:
                return
            meta = self._skill_meta_for(str(skill_id))
            if meta is not None and meta.permissions and "workspace_write" not in meta.permissions:
                raise PermissionDenied(
                    f"skill {skill_id} missing workspace_write in permissions"
                )

    def _audit(self, tool: str, args: dict, ok: bool, detail: str, error_code: str | None = None) -> None:
        if self.audit is None:
            return
        # error_code must be set at throw/catch (or result) sites — never infer from
        # script stderr detail (e.g. "index outside range" is not a jail escape).
        code = error_code
        try:
            self.audit.record(
                tool, args, ok, detail, turn_id=self.turn_id,
                session_id=self.session_id, error_code=code,
            )
        except Exception:
            from office_agent.diagnostic import emit
            emit("audit_write_failed", level="error", turn_id=self.turn_id)
        if not ok and code in {"workspace_scripts_disabled", "sandbox_escape_blocked", "script_timeout", "script_denied"}:
            from office_agent.diagnostic import emit
            ev = "script_timeout" if code == "script_timeout" else "script_denied"
            emit(ev, level="warn", turn_id=self.turn_id, error_code=code, tool=tool)
            if code == "sandbox_escape_blocked":
                self.audit.record_event(
                    "sandbox_escape_blocked", outcome="deny",
                    turn_id=self.turn_id, session_id=self.session_id,
                    error_code=code, tool=tool,
                )

    def _workspace_list(self, args: dict) -> dict:
        rel = str(args.get("path", "."))
        entries = self.workspace.list_dir(rel)
        return {"ok": True, "entries": entries}

    def _workspace_read(self, args: dict) -> dict:
        content = self.workspace.read_text(str(args["path"]))
        return {"ok": True, "content": content}

    def _workspace_extract(self, args: dict) -> dict:
        """Normalize .doc/.xls if needed, then extract text units from Office files."""
        rel = str(args["path"])
        path = self.workspace.resolve(rel)
        if not path.is_file():
            return {"ok": False, "error": f"not a file: {rel}"}
        max_chars = int(args.get("max_chars") or 80_000)
        max_units = int(args.get("max_units") or 200)
        force = bool(args.get("force_normalize") or False)
        granularity = str(args.get("granularity") or "section")
        result = extract_file(
            path,
            self.workspace.root,
            max_chars=max_chars,
            max_units=max_units,
            force_normalize=force,
            granularity=granularity,
        )
        payload = result.to_dict()
        # Prefer workspace-relative path in response
        try:
            payload["path"] = str(path.relative_to(self.workspace.root))
        except ValueError:
            pass
        return payload

    def take_pending_looks(self) -> list[dict[str, str]]:
        looks = self.pending_looks
        self.pending_looks = []
        return looks

    def _workspace_look(self, args: dict) -> dict:
        """Prepare one image from the open folder. Bytes stay out of the tool text."""
        if self.block_looks:
            return {"ok": False, "error": "当前模型不接受图片"}
        if self.looks_used >= 4:
            return {"ok": False, "error": "本轮最多查看 4 张图"}
        rel = str(args.get("path") or "")
        if not rel:
            return {"ok": False, "error": "缺少文件路径"}
        path = self.workspace.resolve(rel)
        if not path.is_file():
            return {"ok": False, "error": f"not a file: {rel}"}
        try:
            page = int(args["page"]) if args.get("page") not in (None, "") else None
            slide = int(args["slide"]) if args.get("slide") not in (None, "") else None
            index = int(args.get("index") or 1)
        except (TypeError, ValueError):
            return {"ok": False, "error": "页码或序号不是整数"}
        try:
            raw, mime, label = _load_look_bytes(path, page=page, slide=slide, index=index)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if len(raw) > 8 * 1024 * 1024:
            return {"ok": False, "error": "超过 8MB，未发送"}
        encoded = base64.standard_b64encode(raw).decode("ascii")
        self.looks_used += 1
        self.pending_looks.append(
            {"label": label, "data_url": f"data:{mime};base64,{encoded}"}
        )
        return {"ok": True, "label": label, "note": "图像已准备，将在下一步交给模型"}

    def _workspace_write(self, args: dict) -> dict:
        rel = relocate_write_path(str(args["path"]))
        if rel.startswith(f"{AGENT_WORK_REL}/") or rel.startswith(f"{AGENT_OUTPUT_REL}/"):
            self.workspace.ensure_layout()
        written = self.workspace.write_text(rel, str(args["content"]))
        return {"ok": True, "path": str(written.relative_to(self.workspace.root))}

    def _run_workspace_script(self, args: dict) -> dict:
        """Run a .py file that lives inside the workspace sandbox."""
        rel = relocate_write_path(str(args["path"]))
        argv = [str(a) for a in args.get("args", [])]
        script_path = self.workspace.resolve(rel)
        if not script_path.is_file():
            return {"ok": False, "error": f"script not found in workspace: {rel}"}
        if script_path.suffix.lower() != ".py":
            return {"ok": False, "error": "only .py scripts are allowed in workspace"}
        return self._run_python(script_path, argv, self.workspace.root)

    def _validate_script_name(self, script: str) -> None:
        if ".." in script or script.startswith(("/", "\\")):
            raise ToolError(f"invalid script name: {script}")

    def _skill_dir(self, skill_id: str) -> Path:
        self._validate_script_name(skill_id)
        skills_root = (self._app_data / "skills").resolve()
        skill_dir = (skills_root / skill_id).resolve()
        try:
            skill_dir.relative_to(skills_root)
        except ValueError as e:
            raise ToolError(f"invalid skill_id: {skill_id}") from e
        return skill_dir

    def _list_skill_files(self, skill_dir: Path) -> list[str]:
        out: list[str] = []
        for p in sorted(skill_dir.rglob("*")):
            if "__pycache__" in p.parts:
                continue
            if not p.is_file() or p.suffix.lower() not in SKILL_TEXT_SUFFIXES:
                continue
            out.append(p.relative_to(skill_dir).as_posix())
            if len(out) >= MAX_SKILL_FILE_ENTRIES:
                break
        return out

    def _read_skill(self, args: dict) -> dict:
        """Read one text file from an installed Skill; defaults to SKILL.md."""
        skill_id = str(args["skill_id"])
        rel = str(args.get("file") or "SKILL.md").replace("\\", "/")
        skill_dir = self._skill_dir(skill_id)
        if not skill_dir.is_dir():
            return {"ok": False, "error": f"skill not installed: {skill_id}"}
        self._validate_script_name(rel)
        target = (skill_dir / rel).resolve()
        try:
            target.relative_to(skill_dir)
        except ValueError as e:
            raise ToolError("file path escapes skill directory") from e
        files = self._list_skill_files(skill_dir)
        if not target.is_file():
            return {"ok": False, "error": f"file not found in skill: {rel}", "files": files}
        if target.suffix.lower() not in SKILL_TEXT_SUFFIXES:
            return {"ok": False, "error": f"not a readable text file: {rel}", "files": files}
        raw = target.read_bytes()
        return {
            "ok": True,
            "skill_id": skill_id,
            "file": rel,
            "content": raw[:MAX_SKILL_FILE_BYTES].decode("utf-8", errors="replace"),
            "truncated": len(raw) > MAX_SKILL_FILE_BYTES,
            "files": files,
        }

    def _run_skill_script(self, args: dict) -> dict:
        skill_id = str(args["skill_id"])
        script = str(args["script"])
        argv = [str(a) for a in args.get("args", [])]
        self._validate_script_name(script)
        scripts_dir = (self._skill_dir(skill_id) / "scripts").resolve()
        script_path = (scripts_dir / script).resolve()
        try:
            script_path.relative_to(scripts_dir)
        except ValueError as e:
            raise ToolError("script path escapes skill scripts directory") from e
        if not script_path.is_file():
            return {"ok": False, "error": f"script not found: {script}"}
        skill_dir = self._skill_dir(skill_id)
        return self._run_python(
            script_path,
            argv,
            self.workspace.root,
            allowed_roots=[skill_dir, scripts_dir],
            force_isolate=True,
        )

    def _run_shared_script(self, args: dict) -> dict:
        name = str(args["name"])
        argv = [str(a) for a in args.get("args", [])]
        if ".." in name or "/" in name or "\\" in name:
            raise ToolError(f"invalid shared script name: {name}")
        script_path = self._app_data / "shared-scripts" / f"{name}.py"
        if not script_path.is_file():
            installed = list_shared_script_names(self._app_data)
            avail = "、".join(installed) if installed else "（无）"
            return {
                "ok": False,
                "error": (
                    f"shared script not found: {name}; 已安装: {avail}。"
                    "run_shared_script 不能跑工作区 .py，也没有 python/run_python 这类通用入口。"
                ),
            }
        return self._run_python(
            script_path,
            argv,
            self.workspace.root,
            allowed_roots=[script_path.parent],
            force_isolate=True,
        )

    def _run_python_windows(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        read_roots: list[Path],
        write_roots: list[Path],
    ) -> dict:
        from office_agent.win_sandbox import ScriptIsolationError, run_in_appcontainer

        try:
            proc = run_in_appcontainer(
                cmd,
                cwd=cwd,
                env=env,
                timeout=SCRIPT_TIMEOUT_SEC,
                read_roots=read_roots,
                write_roots=write_roots,
            )
        except ScriptIsolationError as e:
            raise ToolError(f"脚本隔离失败，已拒绝执行: {e}") from e
        except subprocess.TimeoutExpired as e:
            stdout, _ = truncate_output(e.stdout if isinstance(e.stdout, str) else "")
            stderr, _ = truncate_output(e.stderr if isinstance(e.stderr, str) else "")
            return {
                "ok": False,
                "exit_code": -1,
                "stdout": stdout,
                "stderr": (stderr + "\nscript timeout").strip(),
                "error": f"script timeout after {SCRIPT_TIMEOUT_SEC}s",
                "error_code": "script_timeout",
            }
        stdout, out_cut = truncate_output(proc.stdout)
        stderr, err_cut = truncate_output(proc.stderr)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": out_cut or err_cut,
        }

    def _run_python(
        self,
        script: Path,
        argv: list[str],
        cwd: Path,
        *,
        allowed_roots: list[Path] | None = None,
        force_isolate: bool = False,
    ) -> dict:
        argv_roots = [self.workspace.root.resolve()]
        jail_roots = script_jail_roots(
            self.workspace.root,
            self._app_data,
            extra=list(allowed_roots or []),
        )
        if allowed_roots:
            seen_argv = {argv_roots[0]}
            for root in allowed_roots:
                resolved = Path(root).resolve()
                if resolved not in seen_argv:
                    argv_roots.append(resolved)
                    seen_argv.add(resolved)
        assert_argv_within_roots(argv, argv_roots)
        env = build_script_env()
        if self.turn_id:
            env["OFFICE_AGENT_TURN_ID"] = self.turn_id
        script_home = self.workspace.root / AGENT_WORK_REL / "script-home"
        script_home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(script_home)
        env["USERPROFILE"] = str(script_home)
        env["OFFICE_AGENT_SCRIPT_JAIL"] = "1"
        src_root = Path(__file__).resolve().parent.parent
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            str(src_root)
            if not existing_pp
            else str(src_root) + os.pathsep + existing_pp
        )
        # PyInstaller sidecar: sys.executable is office-agent-runtime.exe.
        # Re-enter via --run-script so scripts get a real interpreter context.
        jail_args: list[str] = []
        for root in jail_roots:
            jail_args.extend(["--jail-root", str(Path(root).resolve())])
        if getattr(sys, "frozen", False):
            cmd = [self.python_bin, "--run-script", *jail_args, "--", str(script), *argv]
        else:
            cmd = [
                self.python_bin,
                "-m",
                "office_agent.script_jail_main",
                *jail_args,
                "--",
                str(script),
                *argv,
            ]
        isolate = bool(self.require_script_sandbox) or force_isolate
        if isolate and not sandbox_available():
            raise ToolError(
                "脚本隔离不可用，已拒绝执行。需要 unshare、sandbox-exec 或 Windows AppContainer"
            )
        if isolate and sys.platform == "win32":
            return self._run_python_windows(
                cmd,
                cwd=cwd,
                env=env,
                read_roots=jail_roots,
                write_roots=script_write_roots(self.workspace.root, self._app_data, script_home),
            )
        if isolate and sandbox_available():
            cmd = wrap_isolated_cmd(
                cmd,
                workspace=self.workspace.root,
                write_roots=script_write_roots(self.workspace.root, self._app_data, script_home),
            )
        run_kwargs: dict = {
            "cwd": str(cwd),
            "capture_output": True,
            "text": True,
            "timeout": SCRIPT_TIMEOUT_SEC,
            "env": env,
        }
        if os.name == "posix" and isolate:
            run_kwargs["preexec_fn"] = preexec_isolate
        try:
            proc = subprocess.run(cmd, **run_kwargs)
        except subprocess.TimeoutExpired as e:
            stdout, _ = truncate_output(e.stdout if isinstance(e.stdout, str) else "")
            stderr, _ = truncate_output(e.stderr if isinstance(e.stderr, str) else "")
            return {
                "ok": False,
                "exit_code": -1,
                "stdout": stdout,
                "stderr": (stderr + "\nscript timeout").strip(),
                "error": f"script timeout after {SCRIPT_TIMEOUT_SEC}s",
                "error_code": "script_timeout",
            }
        stdout, out_cut = truncate_output(proc.stdout)
        stderr, err_cut = truncate_output(proc.stderr)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": out_cut or err_cut,
        }

    def _plan_path(self) -> Path:
        return self.workspace.root / PLAN_REL

    def _write_plan_html(self, plan: dict) -> None:
        self.workspace.ensure_layout()
        self.workspace.write_text(PLAN_HTML_REL, render_plan_html(plan))

    def _plan_get(self, args: dict) -> dict:
        plan = load_plan(self._plan_path())
        if plan is None:
            return {"ok": False, "reason": "missing"}
        return {"ok": True, "plan": plan}

    def _plan_create(self, args: dict) -> dict:
        path = self._plan_path()
        existing = load_plan(path)
        if existing is not None and existing.get("status") == "active":
            return {"ok": False, "error": "active plan already exists"}

        goal = str(args.get("goal") or "").strip()
        if not goal:
            return {"ok": False, "error": "goal is required"}

        raw_steps = args.get("steps")
        if not isinstance(raw_steps, list) or len(raw_steps) < 2:
            return {"ok": False, "error": "steps must contain at least 2 items"}

        steps: list[dict] = []
        for i, raw in enumerate(raw_steps):
            if not isinstance(raw, dict):
                return {"ok": False, "error": f"step {i} must be a dict"}
            step_id = raw.get("id")
            title = raw.get("title")
            if not isinstance(step_id, str) or not step_id:
                return {"ok": False, "error": f"step {i} missing id"}
            if not isinstance(title, str) or not title:
                return {"ok": False, "error": f"step {i} missing title"}
            steps.append(
                {
                    "id": step_id,
                    "title": title,
                    "detail": str(raw.get("detail") or ""),
                    "status": "pending",
                    "depends_on": list(raw.get("depends_on") or []),
                    "inputs": list(raw.get("inputs") or []),
                    "outputs": list(raw.get("outputs") or []),
                    "needs_user": bool(raw.get("needs_user") or False),
                    "notes": str(raw.get("notes") or ""),
                }
            )

        now = datetime.now(timezone.utc).isoformat()
        plan = {
            "version": 1,
            "id": f"plan_{uuid.uuid4().hex}",
            "goal": goal,
            "status": "active",
            "approval": "pending",
            "created_at": now,
            "updated_at": now,
            "steps": steps,
            "resume_hint": str(args.get("resume_hint") or "按工作计划未完成项继续"),
        }
        try:
            save_plan(path, plan)
            self._write_plan_html(plan)
        except PlanValidationError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "plan": plan}

    def _plan_update_step(self, args: dict) -> dict:
        path = self._plan_path()
        plan = load_plan(path)
        if plan is None:
            return {"ok": False, "error": "no plan found"}
        step_id = str(args.get("step_id") or "")
        if not step_id:
            return {"ok": False, "error": "step_id is required"}
        try:
            updated = apply_step_update(
                plan,
                step_id,
                status=args.get("status"),
                notes=args.get("notes"),
                outputs=args.get("outputs"),
            )
            save_plan(path, updated)
        except PlanValidationError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "plan": updated}

    def _plan_set_status(self, args: dict) -> dict:
        path = self._plan_path()
        plan = load_plan(path)
        if plan is None:
            return {"ok": False, "error": "no plan found"}
        status = str(args.get("status") or "")
        if not status:
            return {"ok": False, "error": "status is required"}
        try:
            updated = set_plan_status(plan, status)
            save_plan(path, updated)
        except PlanValidationError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "plan": updated}

    def _plan_set_approval(self, args: dict) -> dict:
        path = self._plan_path()
        plan = load_plan(path)
        if plan is None:
            return {"ok": False, "error": "no plan found"}
        approval = str(args.get("approval") or "")
        if not approval:
            return {"ok": False, "error": "approval is required"}
        try:
            updated = set_plan_approval(plan, approval)
            save_plan(path, updated)
            self._write_plan_html(updated)
        except PlanValidationError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "plan": updated}

    def _ask_user(self, args: dict) -> dict:
        q = str(args.get("question") or args.get("prompt") or "")
        return {"ok": True, "pending": True, "question": q, "prompt": q}

    def _finish(self, args: dict) -> dict:
        summary = str(args.get("summary", ""))
        raw = args.get("deliverables")
        if raw is None:
            return {"ok": True, "finished": True, "summary": summary}
        if not isinstance(raw, list):
            return {
                "ok": False,
                "error": "deliverables 须为字符串路径列表",
                "summary": summary,
            }
        paths: list[str] = []
        for item in raw:
            rel = _normalize_rel(str(item or "").strip())
            if not rel:
                continue
            paths.append(rel)
        if not paths:
            return {
                "ok": False,
                "error": "deliverables 为空；有文件产出时须列出工作成果路径",
                "summary": summary,
            }
        missing: list[str] = []
        empty: list[str] = []
        resolved: dict[str, Path] = {}
        for rel in paths:
            try:
                path = self.workspace.resolve(rel)
            except SandboxError:
                missing.append(rel)
                continue
            if not path.is_file():
                missing.append(rel)
                continue
            if path.stat().st_size <= 0:
                empty.append(rel)
                continue
            resolved[rel] = path
        if missing or empty:
            parts: list[str] = []
            if missing:
                parts.append("缺失: " + ", ".join(missing))
            if empty:
                parts.append("空文件: " + ", ".join(empty))
            return {
                "ok": False,
                "error": "交付物校验失败（" + "；".join(parts) + "）。请先写出文件再 finish。",
                "summary": summary,
                "missing": missing,
                "empty": empty,
            }
        structure_errors: list[str] = []
        for rel, path in resolved.items():
            if Path(rel).suffix.lower() != ".xlsx":
                continue
            structure_errors.extend(xlsx_package_errors(path, rel))
        if structure_errors:
            return {
                "ok": False,
                "error": (
                    "交付物不是可打开的 Excel（"
                    + "；".join(structure_errors)
                    + "）。请用技能脚本重新生成，不要手写工作表 XML。"
                ),
                "summary": summary,
            }
        unverified = False
        office_suffixes = {".docx", ".xlsx", ".pptx"}
        zip_magics = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
        for rel in paths:
            try:
                from office_agent.diagnostic import emit

                emit(
                    "deliverable_claimed",
                    turn_id=self.turn_id,
                    session_id=self.session_id,
                    path=rel,
                )
            except Exception:
                pass
            suffix = Path(rel).suffix.lower()
            if suffix not in office_suffixes:
                continue
            path = resolved[rel]
            try:
                with path.open("rb") as f:
                    head = f.read(4)
            except OSError:
                head = b""
            if head in zip_magics:
                kind = suffix.lstrip(".")
            else:
                kind = "other"
                unverified = True
            try:
                from office_agent.diagnostic import emit

                emit(
                    "deliverable_verified",
                    turn_id=self.turn_id,
                    session_id=self.session_id,
                    exists=True,
                    kind=kind,
                    path=rel,
                )
            except Exception:
                pass
        out: dict = {
            "ok": True,
            "finished": True,
            "summary": summary,
            "deliverables": paths,
        }
        if unverified:
            out["unverified"] = True
        return out
