# Chinese skill title and short blurb live in the app, not in SKILL.md.
# The package stays a portable Agent Skill (name + description) for other agents.
from __future__ import annotations

import json
import logging
import re
from typing import Any

from office_agent.skills import SkillError, SkillMeta

logger = logging.getLogger(__name__)

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
SUMMARY_MAX_CHARS = 40


def has_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))


def needs_zh_display(meta: SkillMeta) -> bool:
    """True when the app still owes this skill a Chinese name or a short blurb.

    A Chinese display_name already stored in the package (bundled skills) or in
    the app overlay is enough for the title. A non-Chinese description still
    needs a 精简简介. The skill file itself is never the place those fields are written.
    """
    if not has_cjk(meta.display_name):
        return True
    if has_cjk(meta.summary):
        return False
    if meta.description.strip() and not has_cjk(meta.description):
        return True
    return False


def _extract_json_object(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    if text.startswith("```"):
        lines = text.split("\n")
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("model response has no JSON object")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("model JSON must be an object")
    return data


def _clip_summary(text: str) -> str:
    summary = " ".join((text or "").split())
    if len(summary) <= SUMMARY_MAX_CHARS:
        return summary
    return summary[:SUMMARY_MAX_CHARS].rstrip("，。；、 ")


def localize_installed_skill(meta: SkillMeta, gateway: Any, registry: Any) -> SkillMeta:
    """Ask the model for a Chinese title and blurb, store them on the registry."""
    if meta.path is None:
        raise SkillError("skill path missing; cannot localize")
    want_name = not has_cjk(meta.display_name)
    want_summary = bool(meta.description.strip()) and not has_cjk(meta.description)

    user_payload = {
        "id": meta.id,
        "name": meta.name,
        "description": meta.description or None,
        "need_display_name": want_name,
        "need_summary": want_summary or want_name,
    }
    messages = [
        {
            "role": "system",
            "content": (
                "你是办公软件产品文案助手。为已安装的 Skill 生成界面文案。"
                "只输出一个 JSON 对象，不要 Markdown，不要解释。"
                '{"display_name":"...","summary":"..."}。'
                "display_name：2–12 个汉字的产品短名，不要英文 id。"
                f"summary：一句简体中文精简简介，不超过 {SUMMARY_MAX_CHARS} 字，"
                "说明它做什么、在什么情况下用。不要复述步骤。"
                "不要改写技能 id。这些文字只给本应用界面使用，不会写回技能包。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(user_payload, ensure_ascii=False),
        },
    ]
    resp = gateway.chat(messages)
    content = ""
    try:
        content = resp.choices[0].message.content or ""
    except (AttributeError, IndexError, TypeError) as e:
        raise ValueError(f"unexpected gateway response: {e}") from e

    data = _extract_json_object(content)
    display_name = str(data.get("display_name") or "").strip()
    summary = _clip_summary(str(data.get("summary") or ""))

    if want_name:
        if not display_name or not has_cjk(display_name):
            raise ValueError("model did not return a Chinese display_name")
    else:
        display_name = meta.display_name

    if want_summary:
        if not summary or not has_cjk(summary):
            raise ValueError("model did not return a Chinese summary")
    elif summary and not has_cjk(summary):
        summary = meta.summary

    registry.set_ui(meta.id, display_name=display_name, summary=summary)
    updated = registry._apply_ui(meta)
    updated.display_name = display_name or updated.display_name
    if summary:
        updated.summary = summary
    return updated


def try_localize_installed_skill(
    meta: SkillMeta, gateway_factory: Any, config: Any, registry: Any
) -> SkillMeta:
    """Soft-fail wrapper: on any error, return the original meta unchanged."""
    if not needs_zh_display(meta):
        return meta
    try:
        gateway = gateway_factory(config)
        return localize_installed_skill(meta, gateway, registry)
    except Exception as e:  # noqa: BLE001 — install/list must not fail on locale
        logger.warning("skill zh localize skipped for %s: %s", meta.id, e)
        return meta
