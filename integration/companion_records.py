"""内核记录归一化助手（叶模块：被 companion.py 与 companion_sources.py 共用）。

契约说记录与结果以普通 dict 返回；A 的实现交回的是带 ``to_dict()`` 的 dataclass。
B 侧统一在这里转一次——两种形状都收，下游只见 dict。
"""
from __future__ import annotations


def record_to_dict(value):
    """dict 原样返回；带 ``to_dict`` 的对象调它；纯 dataclass 用 asdict 兜底。"""
    if value is None or isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    import dataclasses  # noqa: PLC0415 - 兜底形状

    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    return dict(value)


def record_to_dicts(items):
    """列表归一化（None 安全）。"""
    return [record_to_dict(item) for item in (items or [])]


def validation_text(value) -> str:
    """校验字段投影成短文本（A 回 dict 时取其中的决策项）。"""
    if isinstance(value, dict):
        for key in ("decision", "result", "status"):
            if value.get(key):
                return str(value[key])
        return ""
    return str(value or "")


def field_of(value, key, default=None):
    """dict 或对象两种形状统一取字段。"""
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


__all__ = ["field_of", "record_to_dict", "record_to_dicts", "validation_text"]
