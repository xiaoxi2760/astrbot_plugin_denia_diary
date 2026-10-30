"""契约要求 CompanionError 从这里导出（adapters/companion/errors.py）。

真身定义在 core（core 不能反向 import adapters），此处 re-export：
``from adapters.companion.errors import CompanionError`` 与
``from core.companion.errors import CompanionError`` 是同一个类。
"""

from __future__ import annotations

try:  # 双分支同 web_api 约定
    from ...core.companion.errors import CompanionError
except ImportError:  # pragma: no cover - 插件根在 sys.path 时
    from core.companion.errors import CompanionError

__all__ = ["CompanionError"]
