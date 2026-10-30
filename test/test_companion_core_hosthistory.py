"""宿主历史回归（验收 A2）。

原缺陷：读取宿主历史时用了 ``conv.content``，而宿主 4.29.x 的
``conversation_manager.get_conversation`` 返回的是旧 DTO ``Conversation``，
历史在 **JSON 字符串** ``conv.history`` → ``AttributeError`` → 被内核吞成空列表
→ 之后每一轮都从零开始（静默失忆，日志只有一行 warning）。

这里钉住：
- 真实返回类型（``Conversation.history`` 字符串 / ``ConversationV2.content`` 列表）
  都能解析；认不出来的形状**抛错**，不返回空列表；
- 经真实返回类型写入一轮再读出一轮，第二轮模型确实收到上一轮 user/assistant；
- 历史读失败 = 本轮明确失败（unavailable），不是"静默当空历史"。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace

import support_companion_core  # noqa: F401  (sys.path 注入)
from adapters.companion.hosthistory import (
    HostHistoryStore,
    messages_from_conversation,
)
from support_companion_core import (
    PLATFORM_ID,
    CompanionCase,
    FakeRunner,
    FakeToolSource,
    make_role,
)

try:  # 真实宿主 DTO（本机装了 astrbot 才有）
    from astrbot.core.db.po import Conversation as HostConversation

    HAS_HOST_DTO = True
except ImportError:  # pragma: no cover - 离线环境
    HAS_HOST_DTO = False

    @dataclass
    class HostConversation:  # type: ignore[no-redef]
        """与宿主 ``Conversation`` 同形的替身（字段与类型一致）。"""

        platform_id: str
        user_id: str
        cid: str
        history: str = ""


@dataclass
class V2Conversation:
    """``ConversationV2`` 同形替身：历史在 ``content``（list 或 None）。"""

    platform_id: str = "denia"
    user_id: str = "u"
    cid: str = "c"
    content: list | None = field(default_factory=list)


class FakeConversationManager:
    """按宿主语义工作的会话管理器替身。

    - ``get_conversation`` 返回**旧 DTO**（``history`` 是 JSON 字符串）——与
      宿主 ``conversation_manager`` 的真实返回形状一致；
    - ``add_message_pair`` 追加一对消息。
    """

    def __init__(self) -> None:
        self.conversations: dict[str, list[dict]] = {}
        self.sessions: dict[str, str] = {}
        self.counter = 0

    async def get_curr_conversation_id(self, umo: str):
        return self.sessions.get(umo)

    async def new_conversation(self, umo: str, persona_id=None, **kwargs) -> str:
        self.counter += 1
        cid = f"cid-{self.counter}"
        self.conversations[cid] = []
        self.sessions[umo] = cid
        return cid

    async def get_conversation(self, umo: str, cid: str):
        history = self.conversations.get(cid)
        if history is None:
            return None
        return HostConversation(
            platform_id="denia", user_id=umo, cid=cid, history=json.dumps(history)
        )

    async def add_message_pair(self, cid: str, user_message, assistant_message) -> None:
        self.conversations.setdefault(cid, []).extend(
            [dict(user_message), dict(assistant_message)]
        )


class ConversationShapeTests(unittest.TestCase):
    def test_host_v1_dto_history_string_is_parsed(self) -> None:
        conv = HostConversation(
            platform_id="qq_bot", user_id="u", cid="c",
            history=json.dumps([
                {"role": "user", "content": "在吗"},
                {"role": "assistant", "content": "在的"},
            ]),
        )
        messages = messages_from_conversation(conv)
        self.assertEqual(
            [(m["role"], m["content"]) for m in messages],
            [("user", "在吗"), ("assistant", "在的")],
        )

    def test_v2_content_list_is_parsed(self) -> None:
        conv = V2Conversation(content=[{"role": "user", "content": "嗨"}])
        self.assertEqual(messages_from_conversation(conv), [{"role": "user", "content": "嗨"}])

    def test_content_json_string_is_parsed(self) -> None:
        conv = SimpleNamespace(content=json.dumps([{"role": "user", "content": "嗨"}]))
        self.assertEqual(messages_from_conversation(conv), [{"role": "user", "content": "嗨"}])

    def test_empty_history_is_empty_list(self) -> None:
        self.assertEqual(messages_from_conversation(HostConversation("p", "u", "c")), [])
        self.assertEqual(messages_from_conversation(V2Conversation(content=None)), [])

    def test_unknown_shape_raises_instead_of_silent_empty(self) -> None:
        """认不出来的形状必须抛错（静默空列表 = 静默失忆）。"""
        with self.assertRaises(ValueError):
            messages_from_conversation(SimpleNamespace(nothing_useful=1))
        with self.assertRaises(ValueError):
            messages_from_conversation(SimpleNamespace(history=123))
        with self.assertRaises(ValueError):
            messages_from_conversation(SimpleNamespace(history="{不是 JSON"))

    @unittest.skipUnless(HAS_HOST_DTO, "需要真实 astrbot 包（宿主 DTO）")
    def test_real_host_dto_is_supported(self) -> None:
        """真实 ``astrbot.core.db.po.Conversation`` 的形状必须被支持。"""
        conv = HostConversation(
            platform_id="qq_bot",
            user_id="u",
            cid="c",
            history=json.dumps([{"role": "user", "content": "真实历史"}]),
        )
        self.assertEqual(len(messages_from_conversation(conv)), 1)


class HostHistoryRoundTripTests(CompanionCase):
    def test_write_then_read_round_trip(self) -> None:
        """经真实返回类型写入一轮再读出一轮：内容原样回来。"""

        async def run():
            manager = FakeConversationManager()
            store = HostHistoryStore(SimpleNamespace(conversation_manager=manager))
            conversation_id = f"{PLATFORM_ID}|chr_x|private|10001"

            await store.append(conversation_id, "我来了", "欢迎")
            messages = await store.load(conversation_id, 10)
            self.assertEqual(
                [(m["role"], m["content"]) for m in messages],
                [("user", "我来了"), ("assistant", "欢迎")],
            )
            # 宿主的会话 id 也被记下了（第二轮读的是同一个会话）
            self.assertTrue(manager.sessions)

        asyncio.run(run())

    def test_second_turn_sees_first_turn(self) -> None:
        """第二轮的模型上下文里有第一轮 user/assistant。"""

        async def run():
            from adapters.companion.bootstrap import create_application

            manager = FakeConversationManager()
            context = SimpleNamespace(conversation_manager=manager)
            tool_source = FakeToolSource()
            app = await create_application(
                context=context,
                data_root=self.root / "data",
                config={"enabled": True, "provider_id": "", "default_characters": {}},
                context_source=None,
                tool_source=tool_source,
                runner=FakeRunner(tool_source=tool_source),
            )
            try:
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="qq"
                )
                captured: list[list[dict]] = []
                runner = app._runner

                original = runner.run_turn

                async def spy(**kwargs):
                    captured.append(list(kwargs["contexts"]))
                    return await original(**kwargs)

                runner.run_turn = spy

                first = await app.chat.execute(actor, "req-hist-1", "第一句")
                self.assertEqual(first.status, "completed")
                self.assertEqual(captured[0], [])  # 首轮没有历史

                second = await app.chat.execute(actor, "req-hist-2", "第二句")
                self.assertEqual(second.status, "completed")
                contents = [(m["role"], m["content"]) for m in captured[1]]
                self.assertIn(("user", "第一句"), contents)
                self.assertIn(("assistant", first.validated_reply), contents)
            finally:
                await app.close()

        asyncio.run(run())

    def test_history_read_failure_fails_turn_instead_of_silent_amnesia(self) -> None:
        """历史读不到 → 本轮明确失败（unavailable），不是静默当空历史。"""

        async def run():
            from adapters.companion.bootstrap import create_application

            class BrokenHistory:
                async def load(self, conversation_id, limit):
                    raise RuntimeError("宿主数据库读不到")

                async def append(self, conversation_id, user_text, assistant_text):
                    return None

            app = await create_application(
                context=None,
                data_root=self.root / "data",
                config={"enabled": True, "provider_id": "", "default_characters": {}},
                context_source=None,
                tool_source=FakeToolSource(),
                runner=FakeRunner(tool_source=FakeToolSource()),
            )
            try:
                app.chat._history = BrokenHistory()
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="qq"
                )
                result = await app.chat.execute(actor, "req-hist-3", "你还记得吗")
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error_code, "unavailable")
                self.assertEqual(app._runner.model_calls, 0)  # 没跑模型就没假装记得
            finally:
                await app.close()

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
