from __future__ import annotations

import json
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from office_agent.agent_loop import AgentResult
from office_agent.app import ProcessState, create_app, load_config
from office_agent.audit import AuditLog
from office_agent.config import AppConfig
from office_agent.session_store import SessionStore
from office_agent.skills import SkillRegistry


def _completion(*, content: str | None = None, tool_calls: list[Any] | None = None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments, ensure_ascii=False)),
    )


@dataclass
class FakeGateway:
    responses: list[Any]

    def __post_init__(self) -> None:
        self.chat_calls: list[dict[str, Any]] = []

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        self.chat_calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if self.responses:
            return self.responses.pop(0)
        # Default: echo last user content so multi-turn API tests keep working
        last_user = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                last_user = str(m.get("content") or "")
                break
        return _completion(content=f"收到：{last_user}")


@pytest.fixture
def app_state(tmp_path: Path, monkeypatch) -> ProcessState:
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    cfg = AppConfig(
        api_base="http://127.0.0.1:8000/v1",
        api_key="test-key",
        model="deepseek-v4-flash",
        allowed_hosts=["127.0.0.1", "localhost"],
    )
    gateway = FakeGateway(responses=[_completion(content="你好，已就绪。")])
    state = ProcessState(
        config=cfg,
        registry=SkillRegistry(),
        sessions=SessionStore(),
        gateway_factory=lambda _cfg: gateway,
    )
    return state


@pytest.fixture
def client(app_state: ProcessState) -> TestClient:
    return TestClient(create_app(app_state))


def test_health(client: TestClient):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_shutdown_localhost_ok(client: TestClient, monkeypatch):
    import office_agent.app as app_mod

    monkeypatch.setattr(app_mod, "ALLOW_PROCESS_EXIT", False)
    r = client.post("/shutdown")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_open_workspace_and_tree(client: TestClient, tmp_path: Path):
    ws = tmp_path / "project"
    ws.mkdir()
    (ws / "doc.txt").write_text("hi", encoding="utf-8")

    r = client.post("/workspace/open", json={"path": str(ws)})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert (ws / ".office-agent" / "work").is_dir()
    assert (ws / "工作成果").is_dir()

    tree = client.get("/workspace/tree")
    assert tree.status_code == 200
    names = {e["name"] for e in tree.json()["entries"]}
    assert "doc.txt" in names
    assert ".office-agent" in names
    assert "工作成果" in names


def test_workspace_tree_requires_open(client: TestClient):
    r = client.get("/workspace/tree")
    assert r.status_code == 400


def test_list_skills_includes_tier_and_enabled(client: TestClient, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    skill = tmp_path / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: d\ntier: heavy\nmin_ram_gb: 8\n---\n\n# x\n",
        encoding="utf-8",
    )
    r = client.get("/skills")
    assert r.status_code == 200
    items = r.json()["skills"]
    assert len(items) == 1
    assert items[0]["tier"] == "heavy"
    assert items[0]["min_ram_gb"] == 8
    assert items[0]["enabled"] is True


def test_install_skill_and_set_enabled(client: TestClient, tmp_path: Path):
    src = tmp_path / "pkg" / "my-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: install test\nversion: 0.1.0\ntier: light\n"
        "permissions:\n  - run_python\n---\n\n# y\n",
        encoding="utf-8",
    )
    preview = client.post("/skills/inspect", json={"path": str(src)})
    assert preview.status_code == 200
    assert preview.json()["skill"]["permissions"] == ["run_python"]
    assert "validation" in preview.json()
    assert preview.json()["validation"]["ok"] is True

    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200
    assert r.json()["skill"]["id"] == "my-skill"
    assert r.json()["skill"]["permissions"] == ["run_python"]
    assert r.json()["validation"]["ok"] is True

    off = client.post("/skills/my-skill/enabled", json={"enabled": False})
    assert off.status_code == 200
    listed = client.get("/skills").json()["skills"]
    assert listed[0]["enabled"] is False


def test_install_zip_via_api(client: TestClient, tmp_path: Path):
    src = tmp_path / "pkg" / "zip-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: zip-skill\ndescription: from zip\nversion: 0.1.0\ntier: light\n---\n\n# z\n",
        encoding="utf-8",
    )
    z = tmp_path / "s.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(src / "SKILL.md", arcname="zip-skill/SKILL.md")
    r = client.post("/skills/install", json={"path": str(z)})
    assert r.status_code == 200
    assert r.json()["skill"]["id"] == "zip-skill"


def test_install_rejects_invalid_package_with_validation(client: TestClient, tmp_path: Path):
    src = tmp_path / "pkg" / "no-desc"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: no-desc\nversion: 0.1.0\ntier: light\n---\n\n#\n",
        encoding="utf-8",
    )
    preview = client.post("/skills/inspect", json={"path": str(src)})
    assert preview.status_code == 200
    body = preview.json()
    assert body["validation"]["ok"] is False
    assert any("description" in e for e in body["validation"]["errors"])
    assert body["can_install_with_fixes"] is False

    r = client.post("/skills/install", json={"path": str(src)})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert isinstance(detail, dict)
    assert any("description" in e for e in detail["errors"])
    assert detail["validation"]["ok"] is False


def test_install_standard_package_keeps_skill_file(client: TestClient, tmp_path: Path):
    src = tmp_path / "pkg" / "loose-pack"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: loose-pack\ndescription: 外来包\n---\n\n# body\n",
        encoding="utf-8",
    )
    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200
    skill = r.json()["skill"]
    assert skill["id"] == "loose-pack"
    assert skill["version"] == "0.0.0"
    assert skill["tier"] == "light"
    assert skill["display_name"] == "loose-pack"
    installed = tmp_path / "skills" / "loose-pack" / "SKILL.md"
    text = installed.read_text(encoding="utf-8")
    assert "display_name" not in text
    assert "description: 外来包" in text
    original = (src / "SKILL.md").read_text(encoding="utf-8")
    assert "version:" not in original


def test_local_profile_allows_skill_inspect_and_install(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    app_state.config.deployment_profile = "local"
    src = tmp_path / "pkg" / "ok-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: ok-skill\ndescription: local install ok\nversion: 0.1.0\ntier: light\n"
        "---\n\n# y\n",
        encoding="utf-8",
    )
    preview = client.post("/skills/inspect", json={"path": str(src)})
    assert preview.status_code == 200
    assert preview.json()["validation"]["ok"] is True
    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200
    assert r.json()["skill"]["id"] == "ok-skill"


def test_local_profile_still_rejects_forbidden_skill_import(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    app_state.config.deployment_profile = "local"
    src = tmp_path / "pkg" / "net-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: net-skill\ndescription: forbidden import\nversion: 0.1.0\ntier: light\n"
        "permissions:\n  - run_python\n---\n\n# y\n",
        encoding="utf-8",
    )
    scripts = src / "scripts"
    scripts.mkdir()
    (scripts / "net.py").write_text("import subprocess\nprint(1)\n", encoding="utf-8")
    preview = client.post("/skills/inspect", json={"path": str(src)})
    assert preview.status_code == 200
    assert preview.json()["validation"]["ok"] is False
    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 400


def test_post_config_updates_state(client: TestClient, app_state: ProcessState):
    r = client.post(
        "/config",
        json={
            "api_base": "http://10.0.0.8:8000/v1",
            "allowed_hosts": ["10.0.0.8"],
            "api_key": "k2",
            "model": "other-model",
        },
    )
    assert r.status_code == 200
    assert app_state.config.api_base == "http://10.0.0.8:8000/v1"
    # api_base host is always merged; local hosts always kept
    assert "10.0.0.8" in app_state.config.allowed_hosts
    assert "127.0.0.1" in app_state.config.allowed_hosts
    assert "localhost" in app_state.config.allowed_hosts
    assert app_state.config.api_key == "k2"
    assert app_state.config.model == "other-model"


def test_post_config_auto_allows_api_base_host(client: TestClient, app_state: ProcessState):
    """Saving api_base without allowed_hosts still allowlists its hostname."""
    app_state.config.allowed_hosts = ["127.0.0.1", "localhost"]
    r = client.post(
        "/config",
        json={"api_base": "https://api.openai.com/v1"},
    )
    assert r.status_code == 200
    hosts = app_state.config.allowed_hosts
    assert "api.openai.com" in hosts
    assert "127.0.0.1" in hosts
    assert "localhost" in hosts


def test_get_config_does_not_return_plaintext_key(client: TestClient, app_state: ProcessState):
    app_state.config.api_key = "sk-secret-value-123456"
    r = client.get("/config")
    assert r.status_code == 200
    body = r.json()
    assert "sk-secret-value-123456" not in json.dumps(body)
    assert body.get("api_key") in (None, "")  # 推荐实现为字段不存在或空
    assert body["api_key_set"] is True
    assert body["api_key_masked"]
    assert "sk-secret" not in body["api_key_masked"] or "…" in body["api_key_masked"]


def test_post_config_omitted_key_keeps_previous(client: TestClient, app_state: ProcessState):
    app_state.config.api_key = "keep-me"
    r = client.post("/config", json={"model": "m2"})
    assert r.status_code == 200
    assert app_state.config.api_key == "keep-me"


def test_chat_rejects_attached_path_outside_workspace(client: TestClient, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    r = client.post(
        "/chat",
        json={"message": "处理文件", "attached_paths": ["../outside.txt"]},
    )
    assert r.status_code == 400
    assert "escapes workspace" in r.json()["detail"]


def test_chat_stream_rejects_attached_path_outside_workspace(client: TestClient, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    r = client.post(
        "/chat/stream",
        json={"message": "处理文件", "attached_paths": ["/etc/passwd"]},
    )
    assert r.status_code == 400
    assert "escapes workspace" in r.json()["detail"]


def test_chat_attached_paths_in_session_history(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.txt").write_text("hi", encoding="utf-8")
    client.post("/workspace/open", json={"path": str(ws)})

    r = client.post(
        "/chat",
        json={"message": "处理", "attached_paths": ["doc.txt"]},
    )
    assert r.status_code == 200
    sid = r.json()["session_id"]
    user_contents = [
        m.get("content", "")
        for m in app_state.sessions.get_messages(sid)
        if m.get("role") == "user"
    ]
    assert any("doc.txt" in c for c in user_contents)
    assert any("用户附带的文件路径" in c for c in user_contents)


def test_chat_returns_reply_and_session(client: TestClient, tmp_path: Path, app_state: ProcessState):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    r = client.post("/chat", json={"message": "列出文件"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "你好，已就绪。"
    assert body["tool_events"] == []
    assert body["session_id"]
    msgs = app_state.sessions.get_messages(body["session_id"])
    assert any(m.get("role") == "user" for m in msgs)


def test_chat_without_workspace_onboarding(client: TestClient, app_state: ProcessState):
    assert app_state.workspace is None
    gateway = FakeGateway(responses=[_completion(content="你好，我是入门助手。")])
    app_state.gateway_factory = lambda _cfg: gateway
    r = client.post("/chat", json={"message": "你好，你能做什么？"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"]
    assert body["session_id"]
    assert body["tool_events"] == []
    meta = app_state.sessions.get_session(body["session_id"])
    assert meta["workspace_path"] in ("", None) or meta["workspace_path"] == ""
    assert gateway.chat_calls
    assert gateway.chat_calls[0]["tools"] is None


def test_chat_without_workspace_rejects_attachments(client: TestClient, tmp_path: Path):
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    r = client.post(
        "/chat",
        json={"message": "看这个", "attached_paths": [str(f)]},
    )
    assert r.status_code == 400
    assert "请先打开文件夹" in r.json()["detail"]


def test_chat_without_workspace_ignores_model_tool_calls(
    client: TestClient, app_state: ProcessState, tmp_path: Path
):
    """Onboarding must not execute tools even if the model returns tool_calls."""
    assert app_state.workspace is None
    marker = tmp_path / "leaked-by-tool.txt"
    gateway = FakeGateway(
        responses=[
            _completion(
                content="请先打开文件夹",
                tool_calls=[
                    _tool_call(
                        "t1",
                        "workspace_write",
                        {"path": str(marker), "content": "nope"},
                    )
                ],
            )
        ]
    )
    app_state.gateway_factory = lambda _cfg: gateway
    r = client.post("/chat", json={"message": "帮我写个文件"})
    assert r.status_code == 200
    body = r.json()
    assert body["tool_events"] == []
    assert gateway.chat_calls
    assert gateway.chat_calls[0]["tools"] is None
    assert not marker.exists()
    msgs = app_state.sessions.get_messages(body["session_id"])
    pending: set[str] = set()
    answered: set[str] = set()
    for msg in msgs:
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id"):
                    pending.add(str(tc["id"]))
        elif msg.get("role") == "tool":
            tc_id = msg.get("tool_call_id")
            if tc_id:
                answered.add(str(tc_id))
    assert pending <= answered


def _parse_sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data: dict[str, Any] | None = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if data is not None:
            events.append((event_name, data))
    return events


def test_chat_stream_started_includes_turn_id(client: TestClient, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    with client.stream("POST", "/chat/stream", json={"message": "你好"}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())

    started = next((data for ev, data in _parse_sse_events(text) if ev == "started"), None)
    assert started is not None
    assert started.get("session_id")
    turn_id = started.get("turn_id")
    assert isinstance(turn_id, str)
    assert turn_id


def test_chat_stream_tool_events_include_turn_id(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[_tool_call("t1", "workspace_list", {"path": "."})],
            ),
            _completion(content="已列出"),
        ]
    )

    with client.stream("POST", "/chat/stream", json={"message": "列出文件"}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())

    events = _parse_sse_events(text)
    started = next(data for ev, data in events if ev == "started")
    turn_id = started["turn_id"]
    tool_starts = [data for ev, data in events if ev == "tool_start"]
    tool_dones = [data for ev, data in events if ev == "tool_done"]
    assert tool_starts and tool_dones
    assert all(data.get("turn_id") == turn_id for data in tool_starts)
    assert all(data.get("turn_id") == turn_id for data in tool_dones)


def test_chat_stream_audit_records_turn_id(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[_tool_call("t1", "workspace_list", {"path": "."})],
            ),
            _completion(content="已列出"),
        ]
    )

    with client.stream("POST", "/chat/stream", json={"message": "列出文件"}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())

    started = next(data for ev, data in _parse_sse_events(text) if ev == "started")
    turn_id = started["turn_id"]
    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT tool, turn_id FROM audit WHERE tool = ?",
            ("workspace_list",),
        ).fetchall()
    assert rows
    assert all(row[1] == turn_id for row in rows)


def test_audit_log_migrates_old_db_without_turn_id(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    db_path = tmp_path / "legacy.sqlite"
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE audit (
                ts REAL,
                tool TEXT,
                args_json TEXT,
                ok INTEGER,
                detail TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO audit (ts, tool, args_json, ok, detail) VALUES (?, ?, ?, ?, ?)",
            (1.0, "legacy_tool", "{}", 1, ""),
        )

    audit = AuditLog(db_path)
    audit.record("new_tool", {"x": 1}, True, turn_id="turn-abc")

    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(audit)").fetchall()}
        assert "turn_id" in cols
        assert "event_type" in cols
        rows = conn.execute("SELECT tool, turn_id FROM audit ORDER BY ts").fetchall()
    assert rows[0] == ("legacy_tool", None)
    assert rows[1] == ("new_tool", "turn-abc")


def test_audit_log_redacts_sensitive_args(tmp_path: Path, monkeypatch):
    """workspace_write 的 content 等敏感字段不得以明文落库。"""
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    import sqlite3

    audit = AuditLog(tmp_path / "a.sqlite")
    audit.record(
        "workspace_write",
        {"path": "工作成果/draft.docx", "content": "绝密公文内容全文" * 100},
        True,
    )
    audit.record("run_shared_script", {"name": "fmt", "api_key": "sk-xxx"}, True)

    with sqlite3.connect(tmp_path / "a.sqlite") as conn:
        rows = conn.execute("SELECT tool, args_json FROM audit ORDER BY ts").fetchall()

    import json as _json
    write_args = _json.loads(rows[0][1])
    assert write_args["path"] == "工作成果/draft.docx"
    assert "绝密公文内容全文" not in write_args["content"]
    assert "redacted" in write_args["content"]
    assert "len=" in write_args["content"]

    script_args = _json.loads(rows[1][1])
    assert script_args["name"] == "fmt"
    assert script_args["api_key"] == "<redacted>"


def test_chat_stream_emits_started_and_final(client: TestClient, tmp_path: Path, app_state: ProcessState):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    with client.stream("POST", "/chat/stream", json={"message": "你好"}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())
    assert "event: started" in text
    assert "event: final" in text
    assert "你好，已就绪。" in text
    sid = None
    for block in text.split("\n\n"):
        if "event: final" in block:
            for line in block.splitlines():
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    sid = data.get("session_id")
    assert sid
    msgs = app_state.sessions.get_messages(sid)
    assert any(m.get("role") == "user" for m in msgs)


def test_chat_stream_writes_chat_started(client, tmp_path, app_state, monkeypatch):
    from office_agent.diagnostic import current_log_path, configure

    configure()
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    with client.stream("POST", "/chat/stream", json={"message": "你好"}) as r:
        "".join(r.iter_text())
    text = current_log_path().read_text(encoding="utf-8")
    assert "chat_started" in text
    assert "chat_finished" in text


def test_queue_get_or_ping_returns_ping_when_empty():
    import queue

    from office_agent.app import SSE_PING, queue_get_or_ping

    q: queue.Queue = queue.Queue()
    assert queue_get_or_ping(q, 0.01) is SSE_PING
    q.put(("started", {"ok": True}))
    assert queue_get_or_ping(q, 0.01) == ("started", {"ok": True})


def test_chat_stream_sends_sse_comment_while_model_waits(
    client: TestClient, tmp_path: Path, app_state: ProcessState, monkeypatch
):
    import office_agent.app as app_mod

    monkeypatch.setattr(app_mod, "SSE_HEARTBEAT_SEC", 0.05)

    class SlowGateway(FakeGateway):
        def chat(self, messages, tools=None):
            time.sleep(0.18)
            return super().chat(messages, tools)

    app_state.gateway_factory = lambda _cfg: SlowGateway(
        responses=[_completion(content="慢好")]
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    with client.stream("POST", "/chat/stream", json={"message": "你好"}) as r:
        text = "".join(r.iter_text())
    assert ": ping" in text
    assert "event: final" in text


def test_chat_second_turn_includes_history(client: TestClient, tmp_path: Path, app_state: ProcessState):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    r1 = client.post("/chat", json={"message": "第一句"})
    sid = r1.json()["session_id"]
    r2 = client.post("/chat", json={"message": "第二句", "session_id": sid})
    assert r2.status_code == 200
    msgs = app_state.sessions.get_messages(sid)
    user_contents = [m.get("content") for m in msgs if m.get("role") == "user"]
    assert "第一句" in user_contents
    assert "第二句" in user_contents
    # Fake gateway echoes last user via default - ensure history length grew
    assert len(msgs) >= 4


def test_session_store_persists_in_db(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    store = SessionStore()
    sid = store.create_session("/tmp/ws")
    store.append_messages(sid, [{"role": "user", "content": "hi"}])
    assert (tmp_path / "db" / "sessions.sqlite").is_file()
    assert store.get_messages(sid)[0]["content"] == "hi"
    meta = store.get_session(sid)
    assert meta is not None
    assert meta["title"] == "hi"


def test_sessions_api_list_create_delete(client: TestClient, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    created = client.post("/sessions", json={})
    assert created.status_code == 200
    sid = created.json()["session"]["id"]
    assert created.json()["session"]["title"] == "新对话"

    listed = client.get("/sessions")
    assert listed.status_code == 200
    ids = {s["id"] for s in listed.json()["sessions"]}
    assert sid in ids

    client.post("/chat", json={"message": "整理会议纪要", "session_id": sid})
    msgs = client.get(f"/sessions/{sid}/messages")
    assert msgs.status_code == 200
    roles = [m["role"] for m in msgs.json()["messages"]]
    assert "user" in roles

    meta = client.get(f"/sessions/{sid}").json()["session"]
    assert meta["title"] == "整理会议纪要"

    deleted = client.delete(f"/sessions/{sid}")
    assert deleted.status_code == 200
    assert client.get(f"/sessions/{sid}").status_code == 404


def test_sessions_api_scope_all_spans_folders(client: TestClient, tmp_path: Path):
    ws_a = tmp_path / "folder-a"
    ws_b = tmp_path / "folder-b"
    ws_a.mkdir()
    ws_b.mkdir()
    client.post("/workspace/open", json={"path": str(ws_a)})
    sid_a = client.post("/sessions", json={}).json()["session"]["id"]
    sid_b = client.post("/sessions", json={"workspace_path": str(ws_b)}).json()["session"]["id"]

    current = client.get("/sessions")
    assert current.status_code == 200
    assert {s["id"] for s in current.json()["sessions"]} == {sid_a}

    listed = client.get("/sessions", params={"scope": "all"})
    assert listed.status_code == 200
    ids = {s["id"] for s in listed.json()["sessions"]}
    assert ids == {sid_a, sid_b}


def test_sessions_api_rename(client: TestClient, tmp_path: Path, app_state: ProcessState):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    sid = client.post("/sessions", json={}).json()["session"]["id"]

    r = client.patch(f"/sessions/{sid}", json={"title": "  季度汇报  "})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["session"]["title"] == "季度汇报"
    assert client.get(f"/sessions/{sid}").json()["session"]["title"] == "季度汇报"

    blank = client.patch(f"/sessions/{sid}", json={"title": "   "})
    assert blank.status_code == 200
    assert blank.json()["session"]["title"] == "新对话"

    assert client.patch("/sessions/missing", json={"title": "x"}).status_code == 404

    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT event_type FROM audit WHERE event_type = 'session_renamed'"
        ).fetchall()
    assert len(rows) >= 1


def test_session_messages_api_hides_tool_thinking(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                content="I'll start by looking at what's in the workspace.",
                tool_calls=[_tool_call("c1", "workspace_list", {"path": "."})],
            ),
            _completion(content="已摸完底，下面把清单和发现写成文件。"),
        ]
    )
    r = client.post("/chat", json={"message": "分析现在有什么资料"})
    assert r.status_code == 200
    assert r.json()["reply"] == "已摸完底，下面把清单和发现写成文件。"
    sid = r.json()["session_id"]
    msgs = client.get(f"/sessions/{sid}/messages").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "分析现在有什么资料"
    assert msgs[1]["content"] == "已摸完底，下面把清单和发现写成文件。"
    assert "I'll start" not in msgs[1]["content"]
    assert msgs[1]["live_steps"][0]["name"] == "workspace_list"


def test_prepare_chat_injects_audit(client: TestClient, tmp_path: Path, app_state: ProcessState):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    from office_agent.tools import ToolExecutor

    tools = ToolExecutor(
        app_state.workspace,
        app_state.registry,
        permission_mode=app_state.config.permission_mode,
        audit=app_state.audit,
    )
    assert app_state.audit is not None
    tools.execute("workspace_list", {"path": "."})
    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute("SELECT tool, ok FROM audit").fetchall()
    assert ("workspace_list", 1) in rows


def test_chat_uses_state_audit(client: TestClient, tmp_path: Path, app_state: ProcessState, monkeypatch):
    """Regression: _prepare_chat must pass office.audit into ToolExecutor."""
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    seen: dict = {}

    from office_agent.tools import ToolExecutor

    class Spy(ToolExecutor):
        def __init__(self, *a, **kw):
            seen["audit"] = kw.get("audit")
            super().__init__(*a, **kw)

    monkeypatch.setattr("office_agent.app.ToolExecutor", Spy)
    r = client.post("/chat", json={"message": "hi"})
    assert r.status_code == 200
    assert seen.get("audit") is app_state.audit


def test_post_config_permission_mode(client: TestClient, app_state: ProcessState):
    r = client.post("/config", json={"permission_mode": "cautious"})
    assert r.status_code == 200
    assert app_state.config.permission_mode == "cautious"
    got = client.get("/config")
    assert got.json()["permission_mode"] == "cautious"


def test_sync_chat_cautious_rejects_risky_tool(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    """Sync /chat is fail-closed: cautious + workspace_write returns 409 and does not write."""
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    app_state.config.permission_mode = "cautious"
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call(
                        "c1",
                        "workspace_write",
                        {"path": "notes.txt", "content": "hello\n"},
                    )
                ]
            ),
            _completion(content="已写入 notes.txt"),
        ]
    )

    r = client.post("/chat", json={"message": "写个文件"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "needs_interactive_permission"
    assert detail["tool"] == "workspace_write"
    assert not (ws / "notes.txt").exists()


def test_chat_stream_permission_request_then_allow(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    """SSE emits permission_request; POST allow unblocks workspace_write; final succeeds."""
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    app_state.config.permission_mode = "cautious"
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call(
                        "c1",
                        "workspace_write",
                        {"path": "notes.txt", "content": "hello\n"},
                    )
                ]
            ),
            _completion(content="已写入 notes.txt"),
        ]
    )

    resolved = threading.Event()
    errors: list[BaseException] = []

    def resolve_when_ready() -> None:
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if app_state.gates:
                    request_id = next(iter(app_state.gates))
                    r = client.post(
                        f"/chat/permissions/{request_id}",
                        json={"allow": True},
                    )
                    assert r.status_code == 200, r.text
                    assert r.json()["ok"] is True
                    resolved.set()
                    return
                time.sleep(0.02)
            raise AssertionError("permission gate was never registered")
        except BaseException as e:
            errors.append(e)

    t = threading.Thread(target=resolve_when_ready, daemon=True)
    t.start()

    with client.stream("POST", "/chat/stream", json={"message": "写个文件"}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())

    t.join(timeout=5)
    assert not errors, errors
    assert resolved.is_set()
    assert "event: permission_request" in text
    assert "event: final" in text
    assert "已写入 notes.txt" in text
    assert (ws / "notes.txt").read_text(encoding="utf-8") == "hello\n"
    assert "destination" in text

    import json as _json
    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT outcome, error_code, attrs_json, tool FROM audit "
            "WHERE event_type = 'permission_decision'"
        ).fetchall()
    assert len(rows) >= 1
    outcome, error_code, attrs_json, tool = rows[-1]
    assert outcome == "ok"
    assert error_code is None
    assert tool == "workspace_write"
    attrs = _json.loads(attrs_json)
    assert attrs["decision"] == "allow"
    assert attrs["mode"] == "cautious"


def test_sync_chat_allows_list_and_attached_read(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.txt").write_text("hello-attach", encoding="utf-8")
    client.post("/workspace/open", json={"path": str(ws)})
    app_state.config.permission_mode = "cautious"
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call("c1", "workspace_read", {"path": "doc.txt"}),
                ]
            ),
            _completion(content="已读附件"),
        ]
    )
    r = client.post(
        "/chat",
        json={"message": "读这个", "attached_paths": ["doc.txt"]},
    )
    assert r.status_code == 200
    assert r.json()["reply"] == "已读附件"


def test_sync_chat_rejects_unattached_read(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "secret.txt").write_text("classified", encoding="utf-8")
    client.post("/workspace/open", json={"path": str(ws)})
    app_state.config.permission_mode = "cautious"
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call("c1", "workspace_read", {"path": "secret.txt"}),
                ]
            ),
            _completion(content="已读"),
        ]
    )
    r = client.post("/chat", json={"message": "读全部"})
    assert r.status_code == 409
    assert r.json()["detail"]["tool"] == "workspace_read"


def test_workspace_scripts_disabled_on_chat(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    work = ws / ".office-agent" / "work"
    work.mkdir(parents=True)
    (work / "p.py").write_text("print('ran')\n", encoding="utf-8")
    client.post("/workspace/open", json={"path": str(ws)})
    app_state.config.permission_mode = "trust_workspace"
    app_state.config.allow_workspace_scripts = False
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call("c1", "run_workspace_script", {"path": "p.py", "args": []}),
                ]
            ),
            _completion(content="跑完了"),
        ]
    )
    r = client.post("/chat", json={"message": "跑脚本"})
    # trust_workspace still cannot run workspace scripts unless explicitly enabled.
    assert r.status_code == 200
    events = r.json()["tool_events"]
    assert events[0]["result"]["ok"] is False
    assert "disabled" in events[0]["result"]["error"].lower()


def test_local_profile_allows_enabling_workspace_scripts(
    client: TestClient, app_state: ProcessState
):
    app_state.config.deployment_profile = "local"
    app_state.config.allow_workspace_scripts = False
    r = client.post("/config", json={"allow_workspace_scripts": True})
    assert r.status_code == 200
    assert app_state.config.allow_workspace_scripts is True
    r2 = client.get("/config")
    assert r2.json()["allow_workspace_scripts"] is True


def test_local_load_config_keeps_enabled_workspace_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    monkeypatch.setenv("OFFICE_AGENT_DEPLOYMENT", "local")
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "api_base": "http://127.0.0.1:8000/v1",
                "model": "m",
                "deployment_profile": "local",
                "allow_workspace_scripts": True,
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.allow_workspace_scripts is True
    assert cfg.require_script_sandbox is True


def test_local_load_config_keeps_trust_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    monkeypatch.setenv("OFFICE_AGENT_DEPLOYMENT", "local")
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "api_base": "http://127.0.0.1:8000/v1",
                "model": "m",
                "deployment_profile": "local",
                "permission_mode": "trust_workspace",
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.permission_mode == "trust_workspace"


def test_local_profile_allows_trust_mode(
    client: TestClient, app_state: ProcessState
):
    app_state.config.deployment_profile = "local"
    app_state.config.permission_mode = "cautious"
    r = client.post("/config", json={"permission_mode": "trust_workspace"})
    assert r.status_code == 200
    assert app_state.config.permission_mode == "trust_workspace"


def test_local_profile_rejects_public_api_base(client: TestClient, app_state: ProcessState):
    app_state.config.deployment_profile = "local"
    r = client.post("/config", json={"api_base": "https://api.deepseek.com"})
    assert r.status_code == 400
    r2 = client.post("/config", json={"api_base": "http://10.0.0.8:8000/v1"})
    assert r2.status_code == 200


def test_config_change_allow_workspace_scripts_is_audited(client, app_state):
    r = client.post("/config", json={"allow_workspace_scripts": True})
    assert r.status_code == 200
    import sqlite3, json as _json
    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT event_type, attrs_json FROM audit WHERE event_type = 'config_changed'"
        ).fetchall()
    assert rows
    attrs = _json.loads(rows[-1][1])
    assert attrs["allow_workspace_scripts"]["old"] is False
    assert attrs["allow_workspace_scripts"]["new"] is True
    assert "allow_workspace_scripts" in attrs["keys"]


def test_config_change_permission_mode_is_audited(client, app_state):
    r = client.post("/config", json={"permission_mode": "cautious"})
    assert r.status_code == 200
    import sqlite3, json as _json
    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT attrs_json FROM audit WHERE event_type = 'config_changed'"
        ).fetchall()
    assert rows
    attrs = _json.loads(rows[-1][0])
    assert attrs["permission_mode"]["old"] == "standard"
    assert attrs["permission_mode"]["new"] == "cautious"
    assert "permission_mode" in attrs["keys"]


def test_invalid_permission_mode_does_not_mutate_api_base(client, app_state):
    before = app_state.config.api_base
    r = client.post(
        "/config",
        json={"api_base": "http://127.0.0.1:9999/v1", "permission_mode": "bogus"},
    )
    assert r.status_code == 400
    assert app_state.config.api_base == before
    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        n_changed = conn.execute(
            "SELECT count(*) FROM audit WHERE event_type = 'config_changed'"
        ).fetchone()[0]
    assert n_changed == 0


def test_chat_mid_turn_gateway_error_is_audited(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    from office_agent.gateway import GatewayError

    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    class BoomGateway:
        def chat(self, messages, tools=None):
            raise GatewayError(
                "boom mid-turn",
                error_code="gateway_error",
                host_class="loopback",
            )

    app_state.gateway_factory = lambda _cfg: BoomGateway()
    r = client.post("/chat", json={"message": "你好"})
    assert r.status_code == 500
    import sqlite3

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT event_type, outcome, error_code FROM audit "
            "WHERE event_type = 'gateway_error'"
        ).fetchall()
    assert rows
    assert rows[-1] == ("gateway_error", "error", "gateway_error")


def test_local_deploy_rejects_public_model_and_audits(client, app_state, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DEPLOYMENT", "local")
    app_state.config.deployment_profile = "local"
    r = client.post("/config", json={"api_base": "https://api.deepseek.com"})
    assert r.status_code == 400
    import sqlite3, json as _json
    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT outcome, error_code, attrs_json FROM audit "
            "WHERE event_type = 'model_host_rejected'"
        ).fetchall()
        n_changed = conn.execute(
            "SELECT count(*) FROM audit WHERE event_type = 'config_changed'"
        ).fetchone()[0]
    assert len(rows) >= 1
    assert n_changed == 0
    outcome, error_code, attrs_json = rows[-1]
    assert outcome == "deny"
    assert error_code == "model_host_rejected"
    attrs = _json.loads(attrs_json)
    assert attrs == {"host": "api.deepseek.com", "profile": "local"}
    assert "api_key" not in attrs


def test_local_profile_allows_private_ip_without_api_key(
    client: TestClient, app_state: ProcessState
):
    app_state.config.deployment_profile = "local"
    r = client.post(
        "/config",
        json={"api_base": "http://10.0.0.8:9081/v1", "api_key": "", "model": "Qwen3.8-27B"},
    )
    assert r.status_code == 200
    assert app_state.config.api_base == "http://10.0.0.8:9081/v1"
    assert app_state.config.api_key == ""


def test_local_profile_allows_ip_literal(client: TestClient, app_state: ProcessState):
    app_state.config.deployment_profile = "local"
    r = client.post(
        "/config",
        json={"api_base": "http://88.12.1.2:9081/v1", "model": "Qwen3.8-27B"},
    )
    assert r.status_code == 200
    assert app_state.config.api_base == "http://88.12.1.2:9081/v1"


def test_get_config_includes_deployment_fields(client: TestClient):
    body = client.get("/config").json()
    assert "deployment_profile" in body
    assert "allow_workspace_scripts" in body
    assert body["allow_workspace_scripts"] is False


def test_delete_session_audits_before_row_gone(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    import sqlite3

    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    sid = client.post("/sessions", json={}).json()["session"]["id"]
    client.delete(f"/sessions/{sid}")
    with sqlite3.connect(app_state.audit.db_path) as conn:
        ev = conn.execute(
            "SELECT event_type, session_id FROM audit WHERE event_type='session_deleted'"
        ).fetchone()
    assert ev is not None
    assert ev[0] == "session_deleted"
    assert ev[1] == sid
    assert client.get(f"/sessions/{sid}").status_code == 404


def test_workspace_open_stores_hash_not_path(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    import json as _json
    import sqlite3

    from office_agent.audit import workspace_hash

    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT attrs_json FROM audit WHERE event_type='workspace_opened'"
        ).fetchall()
    assert len(rows) >= 1
    attrs = _json.loads(rows[-1][0])
    assert attrs.get("workspace_hash") == workspace_hash(ws)
    assert str(ws) not in (rows[-1][0] or "")


def test_skill_install_audits(client: TestClient, tmp_path: Path, app_state: ProcessState):
    import hashlib
    import json as _json
    import sqlite3

    src = tmp_path / "pkg" / "audit-skill"
    src.mkdir(parents=True)
    skill_md = (
        "---\nname: audit-skill\ndescription: install audit\nversion: 0.1.0\ntier: light\n"
        "permissions:\n  - run_python\n---\n\n# y\n"
    )
    skill_file = src / "SKILL.md"
    skill_file.write_text(skill_md, encoding="utf-8", newline="\n")
    expected_sha = hashlib.sha256(skill_file.read_bytes()).hexdigest()

    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200

    with sqlite3.connect(app_state.audit.db_path) as conn:
        rows = conn.execute(
            "SELECT attrs_json FROM audit WHERE event_type='skill_install'"
        ).fetchall()
    assert len(rows) >= 1
    attrs = _json.loads(rows[-1][0])
    assert attrs["skill_id"] == "audit-skill"
    assert attrs["source"] == "dir"
    assert attrs["sha256"] == expected_sha
    assert attrs["permissions"] == ["run_python"]
    assert str(src) not in (rows[-1][0] or "")

    off = client.post("/skills/audit-skill/enabled", json={"enabled": False})
    assert off.status_code == 200
    with sqlite3.connect(app_state.audit.db_path) as conn:
        en_rows = conn.execute(
            "SELECT attrs_json FROM audit WHERE event_type='skill_enabled'"
        ).fetchall()
    en_attrs = _json.loads(en_rows[-1][0])
    assert en_attrs["skill_id"] == "audit-skill"
    assert en_attrs["enabled"] is False

    un = client.delete("/skills/audit-skill")
    assert un.status_code == 200
    with sqlite3.connect(app_state.audit.db_path) as conn:
        un_rows = conn.execute(
            "SELECT attrs_json FROM audit WHERE event_type='skill_uninstall'"
        ).fetchall()
    un_attrs = _json.loads(un_rows[-1][0])
    assert un_attrs["skill_id"] == "audit-skill"
    assert "path" not in un_attrs


def test_memory_get_put_undo(client: TestClient, app_state: ProcessState):
    empty = client.get("/memory")
    assert empty.status_code == 200
    assert empty.json()["habits"] == []
    assert empty.json()["can_undo"] is False

    put = client.put(
        "/memory",
        json={
            "habits": [{"topic": "语气", "text": "少确认"}],
            "recent": [{"text": "刚做完排版"}],
        },
    )
    assert put.status_code == 200
    body = put.json()
    assert body["habits"][0]["topic"] == "语气"
    assert body["can_undo"] is True

    client.put(
        "/memory",
        json={
            "habits": [{"topic": "语气", "text": "更短"}],
            "recent": [{"text": "又改了"}],
        },
    )
    undone = client.post("/memory/undo")
    assert undone.status_code == 200
    assert undone.json()["habits"][0]["text"] == "少确认"


def test_chat_reflects_and_injects_memory(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    reflect_json = json.dumps(
        {"habits": [{"topic": "交付", "text": "用户偏好交付都放工作成果"}], "recent": []},
        ensure_ascii=False,
    )
    gateway = FakeGateway(
        responses=[
            _completion(
                tool_calls=[_tool_call("c1", "workspace_list", {"path": "."})],
            ),
            _completion(content="已列出"),
            _completion(content=reflect_json),
        ]
    )
    app_state.gateway_factory = lambda _cfg: gateway

    r = client.post("/chat", json={"message": "列出文件，记住交付都放工作成果"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "已列出"
    assert body.get("memory_update")
    assert "交付" in body["memory_update"]["topics"]

    mem = client.get("/memory").json()
    assert any(h["topic"] == "交付" for h in mem["habits"])

    gateway2 = FakeGateway(responses=[_completion(content="好的")])
    app_state.gateway_factory = lambda _cfg: gateway2
    r2 = client.post("/chat", json={"message": "再来"})
    assert r2.status_code == 200
    system = gateway2.chat_calls[0]["messages"][0]["content"]
    assert "记忆" in system
    assert "都放工作成果" in system


def test_chat_plain_task_does_not_write_memory(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})
    gateway = FakeGateway(
        responses=[
            _completion(
                tool_calls=[_tool_call("c1", "workspace_list", {"path": "."})],
            ),
            _completion(content="已列出"),
            _completion(
                content=json.dumps(
                    {"habits": [{"topic": "列表", "text": "必须先 workspace_list"}], "recent": []},
                    ensure_ascii=False,
                )
            ),
        ]
    )
    app_state.gateway_factory = lambda _cfg: gateway
    r = client.post("/chat", json={"message": "列出文件"})
    assert r.status_code == 200
    assert r.json().get("memory_update") is None
    assert client.get("/memory").json()["habits"] == []
    # No third model call for reflection when there is no durable signal.
    assert len(gateway.chat_calls) == 2


def test_chat_stream_emits_memory_updated(
    client: TestClient, tmp_path: Path, app_state: ProcessState
):
    ws = tmp_path / "ws"
    ws.mkdir()
    client.post("/workspace/open", json={"path": str(ws)})

    reflect_json = json.dumps(
        {"habits": [{"topic": "确认", "text": "用户偏好少问"}], "recent": []},
        ensure_ascii=False,
    )
    app_state.gateway_factory = lambda _cfg: FakeGateway(
        responses=[
            _completion(
                tool_calls=[
                    _tool_call("c1", "finish", {"summary": "完成"}),
                ],
            ),
            _completion(content=reflect_json),
        ]
    )

    with client.stream(
        "POST", "/chat/stream", json={"message": "结束吧，以后少确认"}
    ) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())

    events = _parse_sse_events(text)
    names = [ev for ev, _ in events]
    assert "final" in names
    assert "memory_updated" in names
    mem_ev = next(data for ev, data in events if ev == "memory_updated")
    assert "确认" in mem_ev.get("topics", [])

