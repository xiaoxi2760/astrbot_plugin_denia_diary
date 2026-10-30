"""最终对白校验：内部 JSON / 工具结果 / 分析 / 动作旁白不得进入设备对白。

预算：``REPAIR_ATTEMPTS = 1``——最多一次带校验意见的重新生成；仍不合格就
降级为固定安全文本（``degraded=True``）。不复刻旧核心的长短预设重试。
"""

from __future__ import annotations

import json
import re

REPAIR_ATTEMPTS = 1
"""修正上限：1 次重新生成。超过即降级，绝不循环重试。"""

SAFE_FALLBACK_REPLY = "……我这边有点走神，晚点再好好聊，好不好？"
"""降级文本：两渠道（QQ/设备）共用，本身就是干净对白。"""

# 内部结构泄漏特征：命中任意一条即不合格
_LEAK_PATTERNS = (
    re.compile(r"```"),  # 代码围栏一律不带出
    re.compile(r"<\|"),
    re.compile(r"</?(?:tool|function|tool_call)", re.IGNORECASE),
    re.compile(r'"(?:request_id|turn_id|call_id|tool_call|tool_calls|validated_reply|validation|degraded|error_code|visibility|memory_id|character_id|conversation_id|scope_id|subject_id)"\s*:'),
    re.compile(r"\b(?:request_id|turn_id|call_id)\s*=", re.IGNORECASE),
    re.compile(r"\bto_dict\b|\bToolSet\b|\bTurnResult\b|tool_loop_agent", re.IGNORECASE),
    re.compile(r"^\s*(?:system|assistant|user|tool)\s*:", re.MULTILINE),
)

# JSON 对象/数组开头（整段输出是数据不是对白）
_JSON_START = re.compile(r"^\s*[\[{]")

# 设备对白要去除的动作/旁白：*...*、（动作：...）、[动作]、【动作】以及
# 行首的 "她笑了笑：" 之类第三人称舞台指示在 style_text 约束下不应出现，
# 这里兜底清理 *斜体动作* 与括号舞台指示。
_ACTION_PAREN = re.compile(r"[（(]\s*(?:动作|旁白|内心|心里|心想|独白)\s*[:：][^）)]*[）)]")
_ACTION_BRACKET = re.compile(r"\[\s*(?:动作|旁白|内心)\s*[:：][^\]]*\]")
_ACTION_STAR = re.compile(r"\*[^*\n]{1,60}\*")


def validate_reply(text: str, *, device: bool) -> dict:
    """校验并尽量清洗模型输出。

    返回报告 dict：``{ok, reply, issues, repaired, degraded}``。
    """
    issues: list[str] = []
    cleaned = _strip_outer(text or "")
    if not cleaned:
        return _report("", ["empty_reply"], repaired=False, degraded=True)

    repaired = False

    # 整段是 JSON：若带 reply/text 字段就取字段，否则算泄漏
    if _JSON_START.match(cleaned):
        extracted = _extract_json_field(cleaned)
        if extracted is not None:
            cleaned = extracted
            repaired = True
        else:
            issues.append("json_payload")

    if device:
        stripped = _strip_device_actions(cleaned)
        if stripped != cleaned:
            repaired = True
            cleaned = stripped

    remaining = _leak_issues(cleaned)
    if remaining:
        issues.extend(remaining)
        return _report(cleaned, issues, repaired=repaired, degraded=True)

    if not cleaned.strip():
        return _report("", issues + ["empty_after_clean"], repaired=repaired, degraded=True)

    return _report(cleaned, issues, repaired=repaired, degraded=False)


def needs_repair(report: dict) -> bool:
    """是否还需要一次（预算内的）重新生成。"""
    return bool(report["degraded"]) and report["reply"] != SAFE_FALLBACK_REPLY


def repair_prompt(original_reply: str, issues: list[str]) -> str:
    """一次修正机会的指令：只输出干净对白，不带任何内部结构。"""
    return (
        "你刚才的回复不符合输出要求，问题：\n- "
        + "\n- ".join(issues or ["包含内部数据"])
        + "\n请重新输出这一句回复本身：只保留说给对方听的口语对白，"
        "不要 JSON、不要代码块、不要工具调用结果、不要任何括号动作或旁白说明。"
        "直接输出对白，别解释。\n\n原始回复：\n"
        + original_reply
    )


def _report(reply: str, issues: list[str], *, repaired: bool, degraded: bool) -> dict:
    return {
        "ok": not degraded,
        "reply": reply,
        "issues": issues,
        "repaired": repaired,
        "degraded": degraded,
        "repair_budget": REPAIR_ATTEMPTS,
    }


def _strip_outer(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        first_break = text.find("\n")
        if first_break != -1:
            text = text[first_break + 1 :]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def _leak_issues(text: str) -> list[str]:
    issues: list[str] = []
    for pattern in _LEAK_PATTERNS:
        if pattern.search(text):
            issues.append("internal_leak")
            break
    if _JSON_START.match(text) and _extract_json_field(text) is None:
        issues.append("json_payload")
    return issues


def _extract_json_field(text: str) -> str | None:
    """整段 JSON 且带 reply/text/content 字段时提取出来，否则 None。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("reply", "text", "content", "message"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _strip_device_actions(text: str) -> str:
    cleaned = _ACTION_PAREN.sub("", text)
    cleaned = _ACTION_BRACKET.sub("", cleaned)
    cleaned = _ACTION_STAR.sub("", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line.strip()).strip()
