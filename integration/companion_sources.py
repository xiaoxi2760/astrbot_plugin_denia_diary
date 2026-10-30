"""契约的 context_source / tool_source 实现（B 侧向陪伴内核提供的日记与生活接入）。

- ``DiaryContextSource.prepare(actor, request_id, text)``：把该 Actor 获准的日记、
  约定、心情、日程、作息与熟悉度上下文渲染成一段短文（与 QQ 钩子同一份 compose）；
  以 (conversation_id, request_id) 去重，重复调用不重复记账。
- ``DiaryContextSource.completed(actor, turn_result)``：以 turn_id 去重的完成通知；
  只关账，不写聊天历史、不生成回复。
- ``DiaryToolSource.tools_for(actor, turn_id)``：返回该 Actor 获准的 AstrBot ToolSet。

QQ 与设备共用同一权限判定：actor → Session（core.session），scope 门与 QQ 私聊同判。
"""
from __future__ import annotations

try:
    from ..core.session import Session
except ImportError:  # pragma: no cover - 顶层上下文（离线单测）
    from core.session import Session

from .companion_records import field_of
from .companion_tools import build_tool_set

SEEN_LIMIT = 512


def session_from_actor(actor) -> Session:
    """Actor → core Session（不依赖平台事件；名字标注靠 name_preference 或 id）。"""
    kind = str(field_of(actor, "conversation_kind") or "private")
    subject = str(field_of(actor, "subject_id") or "")
    group_id = str(field_of(actor, "group_id") or "")
    if kind == "group":
        return Session(
            umo="",
            platform="",
            message_type="GroupMessage",
            session_id=group_id,
            group_id=group_id,
            sender_id=subject,
            sender_name="",
            group_name="",
        )
    return Session(
        umo="",
        platform="",
        message_type="FriendMessage",
        session_id=subject,
        sender_id=subject,
        sender_name="",
    )


class DiaryContextSource:
    def __init__(self, plugin) -> None:
        self._plugin = plugin
        self._prepared: dict[str, str] = {}
        self._completed: list[str] = []
        self._completed_seen: set[str] = set()

    async def prepare(self, actor, request_id, text) -> dict:
        key = f"{field_of(actor, 'conversation_id')}|{request_id}"
        cached = self._prepared.get(key)
        if cached is not None:
            return {"text": cached}
        composed = await self._compose(actor, str(text or ""))
        self._prepared[key] = composed
        while len(self._prepared) > SEEN_LIMIT:
            self._prepared.pop(next(iter(self._prepared)))
        return {"text": composed}

    async def completed(self, actor, turn_result) -> None:
        # A 交回的 TurnResult 可能是 dataclass：统一走 field_of（dict/对象两收）。
        turn_id = str(field_of(turn_result, "turn_id") or "")
        if not turn_id or turn_id in self._completed_seen:
            return  # 以 turn_id 去重：完成通知不重复记账
        self._completed_seen.add(turn_id)
        self._completed.append(turn_id)
        while len(self._completed) > SEEN_LIMIT:
            self._completed_seen.discard(self._completed.pop(0))

    async def _compose(self, actor, text: str) -> str:
        plugin = self._plugin
        runtime = plugin._manager.resolve(str(field_of(actor, "scope_id") or ""))
        if runtime is None:
            return ""
        session = session_from_actor(actor)
        with plugin._bind_runtime(runtime):
            # QQ 与设备同一权限判定：范围外不提供任何日记/生活上下文
            if plugin._scope_denied_reason(session):
                return ""
            prepared = await plugin.prepare_session_turn(session, query_text=text)
            return plugin.render_session_context(prepared)


class DiaryToolSource:
    def __init__(self, plugin) -> None:
        self._plugin = plugin

    def _ensure_active(self):
        """内核的回合授权复核（可为空：内核没就绪时没有在途回合）。"""
        wiring = getattr(self._plugin, "_companion", None)
        app = getattr(wiring, "app", None)
        chat = getattr(app, "chat", None)
        checker = getattr(chat, "ensure_turn_active", None)
        return checker

    async def tools_for(self, actor, turn_id):
        plugin = self._plugin
        session = session_from_actor(actor)
        return build_tool_set(
            plugin, actor, session, str(turn_id or ""),
            ensure_active=self._ensure_active(),
        )


__all__ = ["DiaryContextSource", "DiaryToolSource", "session_from_actor", "compose", "Diary"]
