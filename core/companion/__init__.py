"""原生陪伴内核（任务一 A）：零 AstrBot 依赖、可离线测试的领域层。

对外工厂在 ``adapters/companion/bootstrap.py``；本包只含领域逻辑：
角色、身份、记忆、回合账本、聊天协调与对白校验。
"""

from .errors import CompanionError
from .types import Actor, Memory, Role, TurnResult

__all__ = ["Actor", "CompanionError", "Memory", "Role", "TurnResult"]
