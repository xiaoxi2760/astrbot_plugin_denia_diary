"""astrbot 导入的唯一降级点（adapters/companion 版，模式同 ``web_api/_web.py``）。

- 真机：全部来自 astrbot 官方模块；
- 离线（单测/无宿主环境）：提供**同形最小替身**，保证本包可以 import、
  适配层逻辑（事件消费、ToolSet 组装、门控方向）可以离线测试。

替身只用于 import 存活与离线测试，不能证明实机行为——真实宿主 SDK 测试
单独列在交付记录里。
"""

from __future__ import annotations

from dataclasses import dataclass, field as _dc_field
from typing import Any

try:  # pragma: no cover - 取决于运行环境
    from astrbot.api import FunctionTool, ToolSet  # type: ignore[attr-defined]
    from astrbot.core.agent.tool import ToolSet as _ToolSetCore  # type: ignore
    from astrbot.core.message.components import Plain  # type: ignore
    from astrbot.core.message.message_event_result import (  # type: ignore
        MessageChain,
        MessageEventResult,
    )
    from astrbot.core.platform.astr_message_event import AstrMessageEvent  # type: ignore
    from astrbot.core.platform.astrbot_message import (  # type: ignore
        AstrBotMessage,
        MessageMember,
    )
    from astrbot.core.platform.message_type import MessageType  # type: ignore
    from astrbot.core.platform.platform_metadata import PlatformMetadata  # type: ignore

    ASTRBOT_AVAILABLE = True
except ImportError:  # 离线降级：最小同形替身
    ASTRBOT_AVAILABLE = False

    @dataclass
    class ToolSchema_:  # noqa: N801 - 内部替身
        name: str
        description: str
        parameters: dict

    @dataclass
    class FunctionTool(ToolSchema_):
        handler: Any = None
        handler_module_path: str | None = None
        active: bool = True

        async def call(self, context: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

    @dataclass
    class ToolSet:
        tools: list = _dc_field(default_factory=list)

        def empty(self) -> bool:
            return not self.tools

        def add_tool(self, tool: Any) -> None:
            for index, existing in enumerate(self.tools):
                if existing.name == tool.name:
                    self.tools[index] = tool
                    return
            self.tools.append(tool)

        def get_tool(self, name: str) -> Any:
            for tool in self.tools:
                if tool.name == name:
                    return tool
            return None

        def remove_tool(self, name: str) -> None:
            self.tools = [tool for tool in self.tools if tool.name != name]

    class _Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    Plain = _Plain

    class MessageChain:
        def __init__(self, chain: list | None = None) -> None:
            self.chain = chain or []

        @staticmethod
        def chain_one(text: str) -> "MessageChain":
            return MessageChain([Plain(text)])

        def get_plain_text(self) -> str:
            return "".join(getattr(part, "text", "") for part in self.chain)

    class MessageEventResult:
        def __init__(self) -> None:
            self.chain: list | None = None
            self._stopped = False

        def message(self, text: str) -> "MessageEventResult":
            self.chain = [Plain(text)]
            return self

        def stop_event(self) -> "MessageEventResult":
            self._stopped = True
            return self

        def is_stopped(self) -> bool:
            return self._stopped

    class MessageType:
        FRIEND_MESSAGE = "FriendMessage"
        GROUP_MESSAGE = "GroupMessage"

        _values = {FRIEND_MESSAGE, GROUP_MESSAGE}

        @classmethod
        def is_valid(cls, value: str) -> bool:
            return value in cls._values

    class MessageMember:
        def __init__(self, user_id: str = "", nickname: str | None = None) -> None:
            self.user_id = user_id
            self.nickname = nickname

    class _Group:
        def __init__(self, group_id: str = "") -> None:
            self.group_id = group_id

    class AstrBotMessage:
        def __init__(self) -> None:
            self.type = MessageType.FRIEND_MESSAGE
            self.self_id = ""
            self.session_id = ""
            self.message_id = ""
            self.group = None
            self.sender = MessageMember()
            self.message: list = []
            self.message_str = ""
            self.raw_message = None
            self.timestamp = 0

        @property
        def group_id(self) -> str:
            return self.group.group_id if self.group else ""

    @dataclass
    class PlatformMetadata:
        name: str
        description: str
        id: str

    class AstrMessageEvent:
        """最小同形替身：暴露适配层用到的鸭子类型面。"""

        def __init__(
            self,
            message_str: str,
            message_obj: AstrBotMessage,
            platform_meta: PlatformMetadata,
            session_id: str,
        ) -> None:
            self.message_str = message_str
            self.message_obj = message_obj
            self.platform_meta = platform_meta
            self.session_id = session_id
            self.role = "member"
            self.is_wake = False
            self.is_at_or_wake_command = False
            self._extras: dict[str, Any] = {}
            self._force_stopped = False
            self.call_llm = False
            self._result: MessageEventResult | None = None

        @property
        def unified_msg_origin(self) -> str:
            return f"{self.platform_meta.id}:{self.message_obj.type}:{self.session_id}"

        def get_platform_name(self) -> str:
            return self.platform_meta.name

        def get_platform_id(self) -> str:
            """平台**实例** ID（与宿主 SDK 同名同义：``platform_meta.id``）。

            账号（``self_id``）不是实例 ID：同一适配器类型可挂多个实例，
            拿账号当隔离键会把两个 Bot 的数据混在一起。
            """
            return self.platform_meta.id

        def get_message_str(self) -> str:
            return self.message_str

        def get_self_id(self) -> str:
            return self.message_obj.self_id

        def get_sender_id(self) -> str:
            return self.message_obj.sender.user_id

        def get_group_id(self) -> str:
            return self.message_obj.group_id

        def is_private_chat(self) -> bool:
            return self.message_obj.group is None

        def set_extra(self, key: str, value: Any) -> None:
            self._extras[key] = value

        def get_extra(self, key: str | None = None, default: Any = None) -> Any:
            if key is None:
                return self._extras
            return self._extras.get(key, default)

        def make_result(self) -> MessageEventResult:
            return MessageEventResult()

        def set_result(self, result: MessageEventResult) -> None:
            self._result = result

        def get_result(self) -> MessageEventResult | None:
            return self._result

        def stop_event(self) -> None:
            self._force_stopped = True

        def is_stopped(self) -> bool:
            return self._force_stopped

        def should_call_llm(self, call_llm: bool) -> None:
            # 方向说明（已对照宿主源码）：process_stage 仅在
            # ``not event.call_llm`` 时才运行默认 LLM，所以**置 True**
            # 才是"插件接管、禁止宿主默认回复"。
            self.call_llm = call_llm


__all__ = [
    "ASTRBOT_AVAILABLE",
    "AstrBotMessage",
    "AstrMessageEvent",
    "FunctionTool",
    "MessageChain",
    "MessageEventResult",
    "MessageType",
    "PlatformMetadata",
    "ToolSet",
]
