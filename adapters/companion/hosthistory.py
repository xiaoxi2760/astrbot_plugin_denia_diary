"""宿主侧历史与人设同步：复用 AstrBot 原生 conversation_manager / persona_manager。

- 逻辑会话 → 宿主 umo：``denia:<conversation_id>``（自有命名空间，不与
  平台原生 umo 混用）。QQ 与设备解析到同一 conversation_id，天然共享同一份
  宿主历史。
- 角色宿主人设：persona_id 固定为 ``denia_<character_id>``，创建/更新走
  persona_manager（WebUI 里可见）；聊天实际使用的 system_prompt 由内核
  用 role 数据现拼，这里的人设是同步展示与宿主默认链路的一致性副本。
"""

from __future__ import annotations

import json

try:  # 双分支同 web_api 约定
    from ...core._log import logger
    from ...core.companion.storage import safe_filename
    from ...core.companion.types import Role
except ImportError:  # pragma: no cover
    from core._log import logger
    from core.companion.storage import safe_filename
    from core.companion.types import Role


def umo_for(conversation_id: str) -> str:
    return f"denia:{conversation_id}"


def persona_id_for(character_id: str) -> str:
    return f"denia_{safe_filename(character_id)}"


def character_id_of_conversation(conversation_id: str) -> str:
    parts = conversation_id.split("|")
    return parts[1] if len(parts) > 1 else ""


def messages_from_conversation(conv) -> list[dict]:
    """从宿主会话对象里取出消息列表（兼容 AstrBot 的两种返回形状）。

    宿主 4.29.x 有两套 DTO：
    - ``Conversation``（v1，``conversation_manager.get_conversation`` 的返回形状）：
      历史在 ``history``，是**JSON 字符串**；
    - ``ConversationV2``（数据库行）：历史在 ``content``，是 list 或 None。

    ⚠️ 认不出来就**抛错**，绝不返回空列表假装"没有历史"——那会造成静默失忆
    （模型每一轮都从零开始，而界面看不出任何异常）。
    """
    for attr in ("history", "content", "messages"):
        if not hasattr(conv, attr):
            continue
        raw = getattr(conv, attr)
        if raw is None:
            return []
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as error:
                raise ValueError(f"宿主会话历史不是合法 JSON：{error}") from error
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, dict):
            return [raw]
        raise ValueError(f"宿主会话历史形状不认识：{type(raw).__name__}")
    raise ValueError(f"宿主会话对象没有可读的历史字段：{type(conv).__name__}")


class HostHistoryStore:
    """HistoryStore 的宿主实现（conversation_manager 后端）。"""

    def __init__(self, context) -> None:
        self._context = context

    async def _ensure_cid(self, conversation_id: str) -> str:
        manager = self._context.conversation_manager
        umo = umo_for(conversation_id)
        cid = await manager.get_curr_conversation_id(umo)
        if not cid:
            character_id = character_id_of_conversation(conversation_id)
            cid = await manager.new_conversation(
                umo, persona_id=persona_id_for(character_id)
            )
        return cid

    async def load(self, conversation_id: str, limit: int) -> list[dict]:
        manager = self._context.conversation_manager
        umo = umo_for(conversation_id)
        cid = await self._ensure_cid(conversation_id)
        conv = await manager.get_conversation(umo, cid)
        if conv is None:
            return []
        messages = messages_from_conversation(conv)
        if limit and limit > 0:
            return messages[-limit:]
        return messages

    async def append(self, conversation_id: str, user_text: str, assistant_text: str) -> None:
        manager = self._context.conversation_manager
        cid = await self._ensure_cid(conversation_id)
        await manager.add_message_pair(
            cid,
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        )


class HostPersonaSink:
    """把角色定义同步成宿主人设（尽力而为，失败不影响角色数据）。"""

    def __init__(self, context) -> None:
        self._context = context

    @staticmethod
    def _system_prompt(role: Role) -> str:
        sections = [f"你是「{role.display_name}」。"]
        if role.persona_text:
            sections.append(f"【人设】\n{role.persona_text}")
        if role.style_text:
            sections.append(f"【表达风格】\n{role.style_text}")
        if role.relationship_boundaries:
            sections.append(f"【关系边界】\n{role.relationship_boundaries}")
        return "\n\n".join(sections)

    async def create_persona(self, scope_id: str, role: Role) -> None:
        manager = self._context.persona_manager
        persona_id = persona_id_for(role.character_id)
        try:
            existing = await manager.get_persona(persona_id)
        except Exception:  # noqa: BLE001
            existing = None
        if existing is None:
            await manager.create_persona(
                persona_id, self._system_prompt(role),
            )
        else:
            await manager.update_persona(persona_id, system_prompt=self._system_prompt(role))

    async def update_persona(self, scope_id: str, role: Role) -> None:
        await self.create_persona(scope_id, role)


def wire_persona_sink(roles_service, context) -> None:
    """把宿主人设同步挂到 RoleService（context 缺 persona_manager 时静默跳过）。"""
    manager = getattr(context, "persona_manager", None)
    if manager is None:
        logger.info("[companion] 宿主无 persona_manager，跳过人设同步")
        return
    roles_service.persona_sink = HostPersonaSink(context)
