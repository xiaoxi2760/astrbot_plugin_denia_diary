"""内核配置：只认《并行接口约定》冻结的五个键，不发明等价配置。

``configure(config)`` 热应用由 B 在保存设置后调用；活跃回合在开始时快照配置，
configure 不影响已开始/排队中的回合。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class KernelConfig:
    enabled: bool = True
    provider_id: str = ""
    default_characters: dict[str, str] = field(default_factory=dict)
    max_tool_steps: int = 8
    turn_timeout_seconds: float = 90.0


def normalize_config(raw: dict | None) -> KernelConfig:
    """校验并降级 B 传入的配置；非法值落回默认，不让坏配置炸掉内核。"""
    raw = dict(raw or {})

    enabled = bool(raw.get("enabled", True))

    provider_id = raw.get("provider_id", "")
    if not isinstance(provider_id, str):
        provider_id = ""

    default_characters_raw = raw.get("default_characters") or {}
    default_characters: dict[str, str] = {}
    if isinstance(default_characters_raw, dict):
        for key, value in default_characters_raw.items():
            if isinstance(key, str) and isinstance(value, str) and key and value:
                default_characters[key] = value

    max_tool_steps = _positive_int(raw.get("max_tool_steps"), 8)
    turn_timeout_seconds = _positive_number(raw.get("turn_timeout_seconds"), 90.0)

    return KernelConfig(
        enabled=enabled,
        provider_id=provider_id,
        default_characters=default_characters,
        max_tool_steps=max_tool_steps,
        turn_timeout_seconds=turn_timeout_seconds,
    )


def _positive_int(value: object, default: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _positive_number(value: object, default: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default
