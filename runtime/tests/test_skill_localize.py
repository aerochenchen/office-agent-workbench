from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from office_agent.app import ProcessState, create_app
from office_agent.config import AppConfig
from office_agent.session_store import SessionStore
from office_agent.skill_localize import (
    has_cjk,
    needs_zh_display,
    try_localize_installed_skill,
)
from office_agent.skills import SkillMeta, SkillRegistry, parse_skill_md
from fastapi.testclient import TestClient


def _completion(*, content: str | None = None):
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class RecordingGateway:
    def __init__(self, content: str | None = None, *, error: Exception | None = None):
        self.content = content
        self.error = error
        self.calls = 0

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        self.calls += 1
        if self.error:
            raise self.error
        return _completion(content=self.content)


def test_needs_zh_display_false_when_chinese_name():
    meta = SkillMeta(
        id="government-document-format",
        name="government-document-format",
        description="公文排版",
        display_name="公文排版",
    )
    assert needs_zh_display(meta) is False


def test_needs_zh_display_true_when_english_only():
    meta = SkillMeta(
        id="demo-skill",
        name="demo-skill",
        description="formats documents",
        display_name="",
    )
    assert needs_zh_display(meta) is True
    assert has_cjk(meta.description) is False


def test_needs_zh_display_true_when_description_is_english():
    meta = SkillMeta(
        id="demo-skill",
        name="demo-skill",
        description="formats documents",
        display_name="演示技能",
    )
    assert needs_zh_display(meta) is True


def test_try_localize_stores_ui_without_rewriting_skill(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    skill = tmp_path / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    original = "---\nname: demo-skill\ndescription: formats documents\n---\n\n# Body\n"
    (skill / "SKILL.md").write_text(original, encoding="utf-8")
    meta = parse_skill_md((skill / "SKILL.md").read_text(encoding="utf-8"), skill)
    registry = SkillRegistry()
    gw = RecordingGateway(
        content='{"display_name":"演示技能","summary":"把文档整理成统一格式"}'
    )
    updated = try_localize_installed_skill(meta, lambda _cfg: gw, AppConfig(
        api_base="http://127.0.0.1:8000/v1",
        api_key="k",
        model="m",
        allowed_hosts=["127.0.0.1"],
    ), registry)
    assert gw.calls == 1
    assert updated.display_name == "演示技能"
    assert updated.summary == "把文档整理成统一格式"
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == original
    state = json.loads((tmp_path / "skills_state.json").read_text(encoding="utf-8"))
    assert state["ui"]["demo-skill"]["display_name"] == "演示技能"
    scanned = {m.id: m for m in SkillRegistry().scan()}
    assert scanned["demo-skill"].display_name == "演示技能"
    assert scanned["demo-skill"].summary == "把文档整理成统一格式"


def test_try_localize_soft_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    skill = tmp_path / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: formats documents\ntier: light\n---\n\n# Body\n",
        encoding="utf-8",
    )
    meta = parse_skill_md((skill / "SKILL.md").read_text(encoding="utf-8"), skill)
    gw = RecordingGateway(error=RuntimeError("network down"))
    updated = try_localize_installed_skill(meta, lambda _cfg: gw, AppConfig(
        api_base="http://127.0.0.1:8000/v1",
        api_key="k",
        model="m",
        allowed_hosts=["127.0.0.1"],
    ), SkillRegistry())
    assert updated.display_name == ""
    assert updated.description == "formats documents"


def test_install_localizes_via_api(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    gw = RecordingGateway(
        content='{"display_name":"我的技能","summary":"安装后用来核对中文简介"}'
    )
    state = ProcessState(
        config=AppConfig(
            api_base="http://127.0.0.1:8000/v1",
            api_key="test-key",
            model="deepseek-v4-flash",
            allowed_hosts=["127.0.0.1", "localhost"],
        ),
        registry=SkillRegistry(),
        sessions=SessionStore(),
        gateway_factory=lambda _cfg: gw,
    )
    client = TestClient(create_app(state))

    src = tmp_path / "pkg" / "my-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: install test\nversion: 0.1.0\ntier: light\n---\n\n# y\n",
        encoding="utf-8",
    )
    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200
    skill = r.json()["skill"]
    assert skill["display_name"] == "我的技能"
    assert skill["summary"] == "安装后用来核对中文简介"
    assert skill["description"] == "install test"
    assert gw.calls == 1
    installed = tmp_path / "skills" / "my-skill" / "SKILL.md"
    text = installed.read_text(encoding="utf-8")
    assert "display_name" not in text
    assert "description: install test" in text
    state = json.loads((tmp_path / "skills_state.json").read_text(encoding="utf-8"))
    assert state["ui"]["my-skill"]["display_name"] == "我的技能"


def test_install_succeeds_when_localize_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OFFICE_AGENT_DATA", str(tmp_path))
    gw = RecordingGateway(error=RuntimeError("boom"))
    state = ProcessState(
        config=AppConfig(
            api_base="http://127.0.0.1:8000/v1",
            api_key="test-key",
            model="deepseek-v4-flash",
            allowed_hosts=["127.0.0.1", "localhost"],
        ),
        registry=SkillRegistry(),
        sessions=SessionStore(),
        gateway_factory=lambda _cfg: gw,
    )
    client = TestClient(create_app(state))

    src = tmp_path / "pkg" / "my-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: install test\nversion: 0.1.0\ntier: light\n---\n\n# y\n",
        encoding="utf-8",
    )
    r = client.post("/skills/install", json={"path": str(src), "enabled": True})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["skill"]["id"] == "my-skill"
    # Falls back to English name for display
    assert r.json()["skill"]["display_name"] == "my-skill"
