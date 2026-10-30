"""宿主 Agent 运行器：core 的 AgentRunner 协议 → AstrBot 原生 tool_loop_agent。

关键事实（全部对照宿主 4.29.0 源码核实）：
- ``context.tool_loop_agent(...)`` 会执行工具循环并返回最终 LLMResponse；
  ``context.llm_generate`` / ``provider.text_chat`` **不会**自动执行工具，
  只用于预算内的对白修正（纯文本）。
- 工具派发/返回经 ``BaseAgentRunHooks.on_tool_start/on_tool_end`` 桥接到
  core 的 observer（turn_id/call_id 记账 + 派发前授权复核，拒绝即中止）。
- 设备路径没有真实平台事件：合成一个最小 ``AstrMessageEvent``（带
  denia_* extras），宿主工具（FuncCall）拿到的 event 仍是可用对象。

工具的"写"判定：工具对象可带 ``denia_write`` 属性；未携带的一律按写工具
保守处理（超时/取消时 → uncertain，绝不自动重做）。
"""

from __future__ import annotations

import json
from typing import Any

from . import _shim
from ._shim import (
    ASTRBOT_AVAILABLE,
    AstrBotMessage,
    AstrMessageEvent,
    FunctionTool,
    MessageType,
    PlatformMetadata,
    ToolSet,
)

try:  # 双分支同 web_api 约定
    from ...core._log import logger
    from ...core.companion import errors
    from ...core.companion.bridge import AgentRunResult, ToolEvent
    from ...core.companion.types import Actor
except ImportError:  # pragma: no cover
    from core._log import logger
    from core.companion import errors
    from core.companion.bridge import AgentRunResult, ToolEvent
    from core.companion.types import Actor

from .hosthistory import umo_for

if ASTRBOT_AVAILABLE:  # pragma: no cover - 仅真机
    try:
        from astrbot.core.agent.hooks import BaseAgentRunHooks as _HooksBase
    except ImportError:
        _HooksBase = object
else:
    _HooksBase = object

if ASTRBOT_AVAILABLE:  # pragma: no cover - 仅真机
    try:
        from astrbot.core.agent.hooks import BaseAgentRunHooks as _HooksBase
    except ImportError:
        _HooksBase = object
else:
    _HooksBase = object


# ---------------------------------------------------------------------------
# 内置记忆工具（A 领域工具，经宿主 FunctionTool 协议执行）
# ---------------------------------------------------------------------------


class MemoryRecallTool(FunctionTool):
    """recall：按关键词召回该主体可见的长期记忆。"""

    denia_write = False

    def __init__(self, memories, actor: Actor, turn_id: str) -> None:
        super().__init__(
            name="memory_recall",
            description=(
                "回忆关于当前对话对象的长期记忆（事实、偏好、约定）。"
                "返回与查询最相关的若干条；查不到就直说不记得。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要回忆的关键词"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 6"},
                },
                "required": ["query"],
            },
        )
        self._memories = memories
        self._actor = actor
        self._turn_id = turn_id

    async def call(self, context: Any, **kwargs: Any) -> Any:
        query = str(kwargs.get("query", "")).strip()
        limit = int(kwargs.get("limit") or 6)
        if not query:
            return json.dumps({"ok": False, "error": "query 不能为空"}, ensure_ascii=False)
        records = await self._memories.search(self._actor, query, limit=limit)
        return json.dumps(
            {
                "ok": True,
                "memories": [
                    {"memory_id": m.memory_id, "text": m.text} for m in records
                ],
            },
            ensure_ascii=False,
        )


class MemorySaveTool(FunctionTool):
    """save：写入一条关于当前对象的事实/偏好（带来源与可见范围）。"""

    denia_write = True

    def __init__(
        self,
        memories,
        actor: Actor,
        turn_id: str,
        ensure_active,
    ) -> None:
        super().__init__(
            name="memory_save",
            description=(
                "记住关于当前对话对象的一条长期事实或偏好（一次一条、一句话）。"
                "只记稳定信息（称呼、喜好、重要约定），不要记闲聊琐事。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "一句话事实/偏好"},
                    "shared": {
                        "type": "boolean",
                        "description": "是否允许该角色的其他已授权对象也看到（默认 false）",
                    },
                },
                "required": ["text"],
            },
        )
        self._memories = memories
        self._actor = actor
        self._turn_id = turn_id
        self._ensure_active = ensure_active

    async def call(self, context: Any, **kwargs: Any) -> Any:
        try:
            # 写工具：执行前再复核一次回合授权（撤销/禁用 → 拒绝写）
            await self._ensure_active(self._actor, self._turn_id)
            text = str(kwargs.get("text", "")).strip()
            if not text:
                return json.dumps({"ok": False, "error": "text 不能为空"}, ensure_ascii=False)
            record = {
                "text": text,
                "source": "model",
                "visibility": "character" if bool(kwargs.get("shared")) else "subject",
            }
            memory = await self._memories.create(self._actor, record)
            return json.dumps(
                {"ok": True, "memory_id": memory.memory_id, "text": memory.text},
                ensure_ascii=False,
            )
        except errors.CompanionError as exc:
            return json.dumps({"ok": False, "error": exc.message}, ensure_ascii=False)


class MemoryCorrectTool(FunctionTool):
    """correct：更正既有记忆（按 memory_id，乐观并发）。"""

    denia_write = True

    def __init__(
        self,
        memories,
        actor: Actor,
        turn_id: str,
        ensure_active,
    ) -> None:
        super().__init__(
            name="memory_correct",
            description="更正一条已有记忆的内容（先 memory_recall 拿 memory_id）。",
            parameters={
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string"},
                    "text": {"type": "string", "description": "更正后的一句话"},
                },
                "required": ["memory_id", "text"],
            },
        )
        self._memories = memories
        self._actor = actor
        self._turn_id = turn_id
        self._ensure_active = ensure_active

    async def call(self, context: Any, **kwargs: Any) -> Any:
        try:
            await self._ensure_active(self._actor, self._turn_id)
            memory_id = str(kwargs.get("memory_id", "")).strip()
            text = str(kwargs.get("text", "")).strip()
            if not memory_id or not text:
                return json.dumps(
                    {"ok": False, "error": "memory_id 与 text 不能为空"}, ensure_ascii=False
                )
            current = await self._memories.get_visible(self._actor, memory_id)
            if current is None:
                return json.dumps(
                    {"ok": False, "error": "记忆不存在或不可见"}, ensure_ascii=False
                )
            memory = await self._memories.update(
                self._actor, memory_id, {"text": text}, current.revision
            )
            return json.dumps(
                {"ok": True, "memory_id": memory.memory_id, "text": memory.text},
                ensure_ascii=False,
            )
        except errors.CompanionError as exc:
            return json.dumps({"ok": False, "error": exc.message}, ensure_ascii=False)


MEMORY_TOOL_NAMES = ("memory_recall", "memory_save", "memory_correct")


def build_memory_tools(
    memories, actor: Actor, turn_id: str, ensure_active
) -> list[FunctionTool]:
    return [
        MemoryRecallTool(memories, actor, turn_id),
        MemorySaveTool(memories, actor, turn_id, ensure_active),
        MemoryCorrectTool(memories, actor, turn_id, ensure_active),
    ]


# ---------------------------------------------------------------------------
# 设备事件合成
# ---------------------------------------------------------------------------

_DEVICE_PLATFORM = PlatformMetadata(
    name="denia_device",
    description="达妮娅陪伴设备（PC/桌面端）",
    id="denia_device",
)


class DeviceEventFactory:
    """为没有平台事件的回合（设备 HTTP、QQ 直调 execute）合成最小事件。

    真机：AstrMessageEvent 子类；离线：_shim 同形类。extras 携带 denia_* 供
    B 的工具实现取归属（不许客户端自报，这里由服务端写入）。
    """

    def build(self, actor: Actor, turn_id: str, text: str) -> AstrMessageEvent:
        message_obj = AstrBotMessage()
        is_group = actor.conversation_kind == "group"
        message_obj.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
        message_obj.self_id = actor.scope_id
        message_obj.session_id = actor.conversation_id
        message_obj.message_id = f"denia-{turn_id}"
        if is_group:
            message_obj.group = type("_GroupStub", (), {"group_id": actor.group_id or ""})()
        message_obj.sender = type(
            "_SenderStub", (), {"user_id": actor.subject_id, "nickname": ""}
        )()
        message_obj.message_str = text

        event = _SyntheticDeviceEvent(message_str=text, message_obj=message_obj)
        event.is_wake = True
        event.is_at_or_wake_command = True
        event.set_extra("denia_companion_turn_id", turn_id)
        event.set_extra("denia_scope_id", actor.scope_id)
        event.set_extra("denia_character_id", actor.character_id)
        event.set_extra("denia_subject_id", actor.subject_id)
        event.set_extra("denia_channel", actor.channel)
        event.set_extra("denia_conversation_id", actor.conversation_id)
        return event


class _SyntheticDeviceEvent(AstrMessageEvent):
    """最小事件体：platform_meta 用固定的 denia_device 元数据。"""

    def __init__(self, *, message_str: str, message_obj: AstrBotMessage) -> None:
        super().__init__(
            message_str=message_str,
            message_obj=message_obj,
            platform_meta=_DEVICE_PLATFORM,
            session_id=message_obj.session_id,
        )


# ---------------------------------------------------------------------------
# hooks 桥接
# ---------------------------------------------------------------------------


class _ObserverHooks(_HooksBase):
    """on_tool_start/on_tool_end → core observer（记账 + 授权复核）。"""

    def __init__(self, observer, turn_id: str) -> None:
        self._observer = observer
        self._turn_id = turn_id
        self._counter = 0
        self._pending: list[ToolEvent] = []

    def _next_call_id(self) -> str:
        self._counter += 1
        return f"{self._turn_id}-c{self._counter}"

    async def on_agent_begin(self, run_context: Any) -> None:
        return None

    async def on_tool_start(
        self, run_context: Any, tool: Any, tool_args: dict | None
    ) -> None:
        call_id = self._next_call_id()
        write = bool(getattr(tool, "denia_write", True))
        event = ToolEvent(call_id=call_id, name=tool.name, write=write)
        self._pending.append(event)
        # observer 在派发阶段抛 CompanionError → 中止工具循环
        await self._observer.on_tool_event(self._turn_id, event, phase="dispatch")

    async def on_tool_end(
        self,
        run_context: Any,
        tool: Any,
        tool_args: dict | None,
        tool_result: Any,
    ) -> None:
        if not self._pending:
            return
        event = self._pending.pop(0)
        event.outcome = "done"
        await self._observer.on_tool_event(self._turn_id, event, phase="result")

    async def on_agent_done(self, run_context: Any, llm_response: Any) -> None:
        return None


# ---------------------------------------------------------------------------
# HostAgentRunner
# ---------------------------------------------------------------------------


class HostAgentRunner:
    """AgentRunner 协议的宿主实现（tool_loop_agent / llm_generate）。"""

    def __init__(self, context, *, tool_source=None, memories, ensure_active, config_getter) -> None:
        self._context = context
        self._tool_source = tool_source
        self._memories = memories
        self._ensure_active = ensure_active
        self._config_getter = config_getter
        self._event_factory = DeviceEventFactory()

    def bind_ensure_active(self, func) -> None:
        """装配完成后回填回合授权复核函数（chat.ensure_turn_active）。"""
        self._ensure_active = func

    # -- AgentRunner 协议 ----------------------------------------------------

    async def run_turn(
        self,
        *,
        actor: Actor,
        turn_id: str,
        channel: str,
        system_prompt: str,
        prompt: str,
        contexts: list[dict],
        max_steps: int,
        observer,
        allow_tools: bool = True,
    ) -> AgentRunResult:
        provider_id = await self._resolve_provider_id(actor)
        event = self._event_factory.build(actor, turn_id, prompt)

        hooks = _ObserverHooks(observer, turn_id)

        tools: ToolSet | None = None
        if allow_tools:
            tools = await self._assemble_tools(actor, turn_id)

        try:
            if tools is None or tools.empty():
                response = await self._context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    contexts=contexts,
                )
            else:
                response = await self._context.tool_loop_agent(
                    event=event,
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    contexts=contexts,
                    tools=tools,
                    max_steps=max(1, int(max_steps)),
                    agent_hooks=hooks,
                )
        except errors.CompanionError:
            raise
        except Exception as exc:  # noqa: BLE001 - 宿主异常归一为 AgentRunResult.error
            logger.error(f"[companion] 宿主 agent 调用失败: {exc}")
            return AgentRunResult(text="", error=str(exc))

        text = ""
        if response is not None:
            text = (getattr(response, "completion_text", "") or "").strip()
        return AgentRunResult(text=text)

    async def tool_names(self, actor: Actor) -> list[str]:
        names = list(MEMORY_TOOL_NAMES)
        if self._tool_source is not None:
            try:
                toolset = await self._tool_source.tools_for(actor, "capabilities")
                names.extend(
                    tool.name
                    for tool in getattr(toolset, "tools", []) or []
                    if getattr(tool, "name", "")
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[companion] capabilities 取工具清单失败: {exc}")
        return names

    # -- 内部 -----------------------------------------------------------------

    async def _assemble_tools(self, actor: Actor, turn_id: str) -> ToolSet:
        toolset = ToolSet()
        for tool in build_memory_tools(
            self._memories, actor, turn_id, self._ensure_active
        ):
            toolset.add_tool(tool)
        if self._tool_source is not None:
            external = await self._tool_source.tools_for(actor, turn_id)
            for tool in getattr(external, "tools", []) or []:
                toolset.add_tool(tool)
        return toolset

    async def _resolve_provider_id(self, actor: Actor) -> str:
        config = self._config_getter()
        if config.provider_id:
            provider = self._context.get_provider_by_id(config.provider_id)
            if provider is None:
                raise errors.unavailable(f"配置的模型 provider 不存在: {config.provider_id}")
            return config.provider_id
        try:
            return await self._context.get_current_chat_provider_id(
                umo_for(actor.conversation_id)
            )
        except Exception as exc:  # noqa: BLE001
            raise errors.unavailable("没有可用的模型 provider（检查宿主模型配置）") from exc
