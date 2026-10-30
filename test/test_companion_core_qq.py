"""QQ 适配器测试：接管判定、单条回复、防双回、extras 标记、群聊点名。"""

from __future__ import annotations

import asyncio
import unittest

import support_companion_core  # noqa: F401  (sys.path 注入)
from core.companion import errors  # noqa: F401
from support_companion_core import (
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    FakeContextSource,
    FakeRunner,
    FakeToolSource,
    Script,
    make_actor,
    make_app,
    make_qq_event,
    make_role,
)


class QQTakeoverTests(CompanionCase):
    def test_private_message_single_reply_and_markers(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )

            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]

            self.assertEqual(len(results), 1)  # 只回一条
            self.assertEqual(results[0].chain[0].text, runner.script.reply)
            # 宿主默认 LLM 被抑制（True = 插件接管，方向已对照宿主源码）
            self.assertTrue(event.call_llm)
            # denia_* 标记齐全
            turn_id = event.get_extra("denia_companion_turn_id")
            self.assertTrue(turn_id)
            self.assertEqual(event.get_extra("denia_subject_id"), "10001")
            self.assertEqual(event.get_extra("denia_channel"), "qq")
            # 账本记录已投递
            record = app.ledger.get_by_turn(turn_id)
            self.assertIn("qq", record.get("delivered_channels") or [])

        asyncio.run(run())

    def test_unassigned_scope_hands_back_to_host(self) -> None:
        async def run():
            app, runner, _ = await make_app(
                self.root,
                config={"enabled": True, "default_characters": {}},
            )
            await make_role(app)
            event = make_qq_event(self_id="99999", sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(results, [])
            self.assertFalse(event.call_llm)  # 未接管：不碰宿主默认链路

        asyncio.run(run())

    def test_disabled_kernel_hands_back(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": False, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(results, [])

        asyncio.run(run())

    def test_disabled_role_hands_back(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": False},
                expected_revision=role.revision,
            )
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(results, [])
            self.assertFalse(event.call_llm)

        asyncio.run(run())

    def test_roster_denied_subject_hands_back(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            await app.access.set_chat_roster(PLATFORM_ID, ["20001"])
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(results, [])

        asyncio.run(run())

    def test_group_message_without_wake_hands_back(self) -> None:
        """群聊未被 @/唤醒：不接（群接话资格归 B 的调度）。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            event = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="大家聊",
                group_id="g1", at_or_wake=False,
            )
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(results, [])

        asyncio.run(run())

    def test_group_at_message_takes_over_with_group_conversation(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            event = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="@小娅 今天吃啥",
                group_id="g1", at_or_wake=True,
            )
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(len(results), 1)
            turn_id = event.get_extra("denia_companion_turn_id")
            record = app.ledger.get_by_turn(turn_id)
            self.assertEqual(record["conversation_kind"], "group")
            self.assertEqual(record["group_id"], "g1")
            self.assertIn("|group|", record["conversation_id"])

        asyncio.run(run())

    def test_redelivered_message_not_replied_twice(self) -> None:
        """平台重发同一 message_id：查回同一回合但不再发送第二条。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            first_event = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="在吗",
                message_id="MSG-1",
            )
            first = [item async for item in app.qq.handle_event(first_event)]
            self.assertEqual(len(first), 1)

            redelivered = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="在吗",
                message_id="MSG-1",
            )
            second = [item async for item in app.qq.handle_event(redelivered)]
            self.assertEqual(second, [])  # 不双回
            self.assertEqual(runner.model_calls, 1)  # 也没重跑模型

        asyncio.run(run())

    def test_failed_turn_gets_safe_reply(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            runner.error_to_return = "boom"
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(len(results), 1)
            text = results[0].chain[0].text
            self.assertNotIn("boom", text)  # 内部错误不外泄
            self.assertTrue(text)

        asyncio.run(run())

    def test_device_and_qq_share_turn_history(self) -> None:
        """设备入口先聊，QQ 入口接着聊：同一会话历史。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            device_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            await app.chat.execute(device_actor, "req-dev-1", "我是电脑端")
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="QQ 端来了")
            captured = []

            original = runner.run_turn

            async def spy(**kwargs):
                captured.append(list(kwargs["contexts"]))
                return await original(**kwargs)

            runner.run_turn = spy
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(len(results), 1)
            self.assertEqual(len(captured), 1)
            contents = [(m["role"], m["content"]) for m in captured[0]]
            self.assertIn(("user", "我是电脑端"), contents)

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
