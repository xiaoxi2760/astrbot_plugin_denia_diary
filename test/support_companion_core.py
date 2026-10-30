"""陪伴内核测试公共设施（任务一 A 专属；文件名不匹配 test*.py 不会被收集）。

- 临时目录在 ``test/.tmp/companion-a/`` 下按用例隔离，**只删自己建的子目录**，
  不清空共用 ``test/.tmp``（并行约定）。
- ``FakeRunner`` 真实地（async）执行 FakeToolSource 的工具再产出最终回答，
  不是让假 Provider 直接回预设答案——工具调用与最终回答的先后可断言。
- 模型调用次数（``runner.model_calls``）与副作用次数（工具 handler 计数）
  贯穿所有可靠性测试。
"""

from __future__ import annotations

import asyncio
import itertools
import shutil
import sys
import unittest
import uuid
from dataclasses import dataclass, field
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE, _HERE.parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from adapters.companion.bootstrap import create_application  # noqa: E402
from core.companion import errors  # noqa: E402
from core.companion.bridge import AgentRunResult, ToolEvent  # noqa: E402
from core.companion.types import Actor  # noqa: E402

TMP_ROOT = _HERE / ".tmp" / "companion-a"
_counter = itertools.count(1)

PLATFORM_ID = "qq_bot"
"""平台**实例** ID：陪伴内核的实例 scope（= 面板里的实例键）。

与日记多 Bot 隔离同源：``event.get_platform_id()``。
**不是**机器人账号——账号（``self_id``）只是这台实例上的一个机器人。"""

BOT_ACCOUNT = "10000"
"""机器人账号（``event.get_self_id()``）：与 scope 无关，只用于造事件。"""


class CompanionCase(unittest.TestCase):
    """每个用例一个独立临时数据根（test/.tmp/companion-a/<case>-N）。"""

    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = TMP_ROOT / f"{type(self).__name__.lower()}-{next(_counter)}"
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)


# ---------------------------------------------------------------------------
# context_source / tool_source 替身
# ---------------------------------------------------------------------------


class FakeContextSource:
    """B 的日记/生活上下文替身：记录 prepare/completed，每回合各一次。"""

    def __init__(self, text: str = "今天她写过日记，约定了周末去书店") -> None:
        self.text = text
        self.prepared: list[tuple[str, str, str]] = []
        self.completed_calls: list[tuple[str, str]] = []
        self.fail_prepare = False
        self.fail_completed = False

    async def prepare(self, actor: Actor, request_id: str, text: str) -> dict:
        self.prepared.append((actor.subject_id, request_id, text))
        if self.fail_prepare:
            raise RuntimeError("prepare 模拟失败")
        return {"text": self.text}

    async def completed(self, actor: Actor, turn_result) -> None:
        self.completed_calls.append((actor.subject_id, turn_result.turn_id))
        if self.fail_completed:
            raise RuntimeError("completed 模拟失败")


@dataclass
class FakeTool:
    name: str
    description: str
    write: bool
    handler: object
    calls: list = field(default_factory=list)

    def __post_init__(self) -> None:
        # 与宿主 FunctionTool 的约定一致：denia_write 缺省按写工具保守处理
        self.denia_write = self.write

    async def __call__(self, actor, turn_id, call_id, args):
        self.calls.append((turn_id, call_id, dict(args or {})))
        return await self.handler(actor, turn_id, call_id, dict(args or {}))


class FakeToolSet:
    def __init__(self, tools: list[FakeTool]) -> None:
        self.tools = tools

    def empty(self) -> bool:
        return not self.tools

    def get_tool(self, name: str):
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None


class FakeToolSource:
    """B 的获准工具替身：tools_for 按 Actor/turn 提供工具集。"""

    def __init__(self) -> None:
        self._tools: dict[str, FakeTool] = {}
        self.turn_requests: list[tuple[str, str]] = []

    def add_tool(
        self, name: str, handler, *, write: bool = False, description: str = ""
    ) -> FakeTool:
        tool = FakeTool(name=name, description=description, write=write, handler=handler)
        self._tools[name] = tool
        return tool

    async def tools_for(self, actor: Actor, turn_id: str) -> FakeToolSet:
        self.turn_requests.append((actor.subject_id, turn_id))
        return FakeToolSet(list(self._tools.values()))

    def get_tool(self, name: str):
        return self._tools.get(name)

    def tool_names(self) -> list[str]:
        return list(self._tools)


# ---------------------------------------------------------------------------
# AgentRunner 替身：执行工具 → 形成最终回答
# ---------------------------------------------------------------------------


@dataclass
class Script:
    reply: str = "好呀。"
    tools: list = field(default_factory=list)  # [(name, args), ...]


class FakeRunner:
    """可编程 AgentRunner：先真实执行脚本里的工具，再拼最终回答。

    回答里会带上 ``[工具:name=输出]`` 片段，证明"工具被调用后形成最终回答"，
    而不是替身直接吐预设文本。
    """

    def __init__(self, tool_source: FakeToolSource | None = None) -> None:
        self.tool_source = tool_source
        self.memories = None
        self.ensure_active = None
        self.script = Script()
        self.scripts_by_contains: list[tuple[str, Script]] = []
        self.turn_delay = 0.0
        self.model_calls = 0
        self.call_log: list[tuple[str, str]] = []  # (turn_id, "model"|"tool:name")
        self.error_to_return: str | None = None
        self.abort_on_tool: str | None = None

    def bind_memories(self, memories) -> None:
        self.memories = memories

    def bind_ensure_active(self, func) -> None:
        self.ensure_active = func

    def on_text_contains(self, needle: str, script: Script) -> None:
        self.scripts_by_contains.append((needle, script))

    def _script_for(self, prompt: str) -> Script:
        for needle, script in self.scripts_by_contains:
            if needle in prompt:
                return script
        return self.script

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
        self.model_calls += 1
        self.call_log.append((turn_id, "model"))
        script = self._script_for(prompt)

        outputs: list[str] = []
        if allow_tools:
            for name, args in script.tools:
                tool = self.tool_source.get_tool(name) if self.tool_source else None
                if tool is None:
                    outputs.append(f"[工具:{name}=不可用]")
                    continue
                call_id = f"{turn_id}-f{len(outputs) + 1}"
                event = ToolEvent(call_id=call_id, name=name, write=tool.write)
                self.call_log.append((turn_id, f"tool:{name}"))
                if self.abort_on_tool and name == self.abort_on_tool:
                    raise errors.forbidden("回合已撤销")
                await observer.on_tool_event(turn_id, event, phase="dispatch")
                output = await tool(actor, turn_id, call_id, args)
                event.outcome = "done"
                await observer.on_tool_event(turn_id, event, phase="result")
                outputs.append(f"[工具:{name}={output}]")

        if self.turn_delay:
            await asyncio.sleep(self.turn_delay)
        if self.error_to_return is not None:
            return AgentRunResult(text="", error=self.error_to_return)
        reply = script.reply
        if outputs:
            reply = reply.replace("{tools}", " ".join(outputs)) if "{tools}" in reply else reply + "".join(outputs)
        return AgentRunResult(text=reply)

    async def tool_names(self, actor: Actor) -> list[str]:
        names = ["memory_recall", "memory_save", "memory_correct"]
        if self.tool_source is not None:
            names.extend(self.tool_source.tool_names())
        return names


# ---------------------------------------------------------------------------
# 装配与身份辅助
# ---------------------------------------------------------------------------


async def make_app(
    root: Path,
    *,
    config: dict | None = None,
    context_source=None,
    tool_source: FakeToolSource | None = None,
    runner: FakeRunner | None = None,
):
    """离线装配：context=None（内存历史）+ FakeRunner。"""
    tool_source = tool_source or FakeToolSource()
    runner = runner or FakeRunner(tool_source=tool_source)
    app = await create_application(
        context=None,
        data_root=root / "data",
        config=config
        or {
            "enabled": True,
            "provider_id": "",
            "default_characters": {PLATFORM_ID: "placeholder"},
            "max_tool_steps": 4,
            "turn_timeout_seconds": 5,
        },
        context_source=context_source,
        tool_source=tool_source,
        runner=runner,
    )
    return app, runner, tool_source


async def make_role(app, scope_id: str = PLATFORM_ID, **overrides):
    definition = {
        "display_name": overrides.pop("display_name", "达妮娅"),
        "persona_text": overrides.pop("persona_text", "她是温柔的陪伴者。"),
        "style_text": overrides.pop("style_text", "口语、短句、温柔。"),
        "relationship_boundaries": overrides.pop(
            "relationship_boundaries", "只做陪伴，不涉及其他关系。"
        ),
    }
    definition.update(overrides)
    return await app.roles.create(scope_id, definition)


async def make_actor(
    app,
    *,
    scope_id: str = PLATFORM_ID,
    character_id: str | None = None,
    subject_id: str = "10001",
    channel: str = "qq",
    conversation_kind: str = "private",
    group_id: str | None = None,
) -> Actor:
    if character_id is None:
        role = await make_role(app, scope_id=scope_id)
        character_id = role.character_id
    return await app.actors.for_subject(
        scope_id,
        character_id,
        subject_id,
        channel=channel,
        conversation_kind=conversation_kind,
        group_id=group_id,
    )


# ---------------------------------------------------------------------------
# QQ 事件替身（基于 adapters.companion._shim 的同形类）
# ---------------------------------------------------------------------------


def make_qq_event(
    *,
    self_id: str = BOT_ACCOUNT,
    sender_id: str = "10001",
    text: str = "在吗？",
    group_id: str | None = None,
    message_id: str = "",
    at_or_wake: bool = True,
    platform_id: str = PLATFORM_ID,
):
    from adapters.companion._shim import (
        AstrBotMessage,
        MessageMember,
        PlatformMetadata,
    )
    from adapters.companion._shim import AstrMessageEvent as _Event
    from adapters.companion._shim import MessageType as _MessageType

    message_obj = AstrBotMessage()
    if group_id:
        message_obj.type = _MessageType.GROUP_MESSAGE
        message_obj.group = type("G", (), {"group_id": group_id})()
    else:
        message_obj.type = _MessageType.FRIEND_MESSAGE
        message_obj.group = None
    message_obj.self_id = self_id
    message_obj.session_id = group_id or sender_id
    message_obj.message_id = message_id or f"msg-{uuid.uuid4().hex[:8]}"
    message_obj.sender = MessageMember(user_id=sender_id, nickname="测试用户")
    message_obj.message_str = text

    platform_meta = PlatformMetadata(
        name="aiocqhttp", description="QQ", id=platform_id
    )
    event = _Event(
        message_str=text,
        message_obj=message_obj,
        platform_meta=platform_meta,
        session_id=message_obj.session_id,
    )
    event.is_wake = at_or_wake
    event.is_at_or_wake_command = at_or_wake
    return event


__all__ = [
    "BOT_ACCOUNT",
    "CompanionCase",
    "FakeContextSource",
    "FakeRunner",
    "FakeTool",
    "FakeToolSet",
    "FakeToolSource",
    "PLATFORM_ID",
    "Script",
    "TMP_ROOT",
    "make_actor",
    "make_app",
    "make_qq_event",
    "make_role",
]
