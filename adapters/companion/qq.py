"""QQ 入口适配：``qq.handle_event(event)`` 是 async generator，产出零或一条回复。

接管判定（全部不满足则**什么都不产出**，事件原样交还宿主）：
1. 内核 enabled 且 ``default_characters[scope]`` 存在；
   **scope = 本实例的归属钥匙**（``app.resolve_scope(event)``）：宿主注入解析器时
   用宿主给的 runtime scope——与面板/角色/日记/设备绑定**同一把钥匙**
   （单实例模式是 legacy 桶，多实例模式是平台实例 ID）；内核独立运行时
   回落到平台实例 ID（``event.get_platform_id()``），**不是**机器人账号（``self_id``）；
2. 角色存在且 enabled；
3. 私聊，或群聊且被 @/唤醒（群接话资格的完整调度归 B，这里只接"点名"）；
4. 权限名单放行（for_subject 内判定）。

防双回（三道闸）：
- ``event.should_call_llm(True)``：宿主 process_stage 仅在 ``not call_llm``
  时才跑默认 LLM（**方向已对照宿主源码核实**，docstring 有误导性）；
- 本 generator 最多 yield 一条结果；
- 账本 ``delivered_channels``：平台重发同一 message_id → 查回同一回合，
  已投递过就不再发送。

标记：``event.set_extra("denia_companion_turn_id", turn_id)`` 等 denia_* extras，
B 的日记钩子识别后不重复 prepare/记账/回复。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

from ._shim import MessageEventResult

try:  # 双分支同 web_api 约定
    from ...core._log import logger
    from ...core.companion import errors, validation
except ImportError:  # pragma: no cover
    from core._log import logger
    from core.companion import errors, validation

DELIVERY_KEY = "denia_companion_turn_id"


class CompanionQQ:
    def __init__(self, app) -> None:
        self._app = app

    async def handle_event(self, event: Any) -> AsyncIterator[MessageEventResult]:
        app = self._app
        config = app.current_config()
        if not config.enabled:
            return

        scope_id = await app.resolve_scope(event)
        if not scope_id:
            # 拿不到实例归属 = 归属不明：拒绝接管（绝不回落成"公共实例"）。
            logger.warning(
                "[companion] QQ 事件取不到实例归属（scope），不接管"
            )
            return
        character_id = config.default_characters.get(scope_id)
        if not character_id:
            return

        role = await app.roles.get(scope_id, character_id)
        if role is None or not role.enabled:
            return

        sender_id = str(event.get_sender_id() or "")
        if not sender_id:
            return
        is_group = not event.is_private_chat()
        group_id = str(event.get_group_id() or "") if is_group else None
        if is_group and not group_id:
            return
        # 群聊只接"点名"（@ 或唤醒）；泛群聊接话资格由 B 的调度模块另行接入
        if is_group and not (getattr(event, "is_at_or_wake_command", False) or getattr(event, "is_wake", False)):
            return

        try:
            actor = await app.actors.for_subject(
                scope_id,
                character_id,
                sender_id,
                channel="qq",
                conversation_kind="group" if is_group else "private",
                group_id=group_id,
            )
        except errors.CompanionError as exc:
            logger.info(f"[companion] QQ 事件不接管: {exc.code}")
            return

        text = (event.get_message_str() or "").strip()
        if not text:
            return
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        request_id = f"qq-{scope_id}-{message_id}" if message_id else f"qq-{uuid.uuid4().hex}"

        try:
            turn = await app.chat.execute(actor, request_id, text)
        except errors.CompanionError as exc:
            logger.warning(f"[companion] QQ 回合被拒绝: {exc.code} {exc.message}")
            return

        # 标记本轮 + 抑制宿主默认 LLM（True = 插件接管；见模块 docstring）
        event.set_extra(DELIVERY_KEY, turn.turn_id)
        event.set_extra("denia_scope_id", actor.scope_id)
        event.set_extra("denia_character_id", actor.character_id)
        event.set_extra("denia_subject_id", actor.subject_id)
        event.set_extra("denia_channel", "qq")
        event.set_extra("denia_conversation_id", actor.conversation_id)
        event.should_call_llm(True)

        reply = self._reply_for(turn)
        if reply is None:
            return
        try:
            first_delivery = await app.chat.mark_channel_delivered(
                actor, turn.turn_id, "qq"
            )
        except errors.CompanionError:
            first_delivery = False
        if not first_delivery:
            return  # 平台重发 / 其他入口已回复：不再发第二条
        yield event.make_result().message(reply)

    @staticmethod
    def _reply_for(turn) -> str | None:
        if turn.status == "completed" and turn.validated_reply:
            return turn.validated_reply
        if turn.status == "completed":
            return validation.SAFE_FALLBACK_REPLY
        if turn.status == "uncertain":
            # 结局不明：给一句安全对白，不重做、不重复执行写工具
            return "……我这边好像断了一下，刚才那件事你再说一次好吗？"
        if turn.status == "failed":
            code = turn.error_code or ""
            if code in ("forbidden", "not_found", "conflict"):
                return None  # 归属问题：保持沉默（本轮已由我们接管）
            return "……我这边出了点小状况，稍后再聊好吗？"
        # accepted/running：并发同 request_id 查回的快照，等首个入口投递
        return None
