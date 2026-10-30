"""聊天历史存储契约。

只有一个写入者：ChatService（经 ``append``）。宿主实现用 AstrBot 原生
``conversation_manager``（adapters 层）；这里附带的 ``InMemoryHistoryStore``
只服务离线单测与临时用途，生产装配（bootstrap）永远装配宿主实现。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class HistoryStore(Protocol):
    async def load(self, conversation_id: str, limit: int) -> list[dict]:
        """返回该逻辑会话最近 limit 条 OpenAI 格式消息（role/content dict）。"""
        ...

    async def append(self, conversation_id: str, user_text: str, assistant_text: str) -> None:
        """一次提交一对消息；失败抛异常（调用方据此收敛回合状态）。"""
        ...


class InMemoryHistoryStore:
    """dict 内存实现：仅离线测试/临时演示，不落盘、不进生产装配。"""

    def __init__(self) -> None:
        self._data: dict[str, list[dict]] = {}

    async def load(self, conversation_id: str, limit: int) -> list[dict]:
        return list(self._data.get(conversation_id, []))[-limit:]

    async def append(self, conversation_id: str, user_text: str, assistant_text: str) -> None:
        history = self._data.setdefault(conversation_id, [])
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": assistant_text})

    def dump(self, conversation_id: str) -> list[dict]:
        return list(self._data.get(conversation_id, []))
