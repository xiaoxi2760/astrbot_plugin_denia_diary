"""实例 scope 回归：QQ 必须按**平台实例 ID** 归属，不按机器人账号。

背景（验收 A1）：适配器曾用 ``event.get_self_id()``（机器人账号）当 scope。
面板在平台实例（``qq_bot``）下建角色并保存默认映射，账号是另一串数字，
于是接管判定永远落空：回复 0 条、模型调用 0 次。

这里钉住的不变式：
- scope = ``event.get_platform_id()``（与日记多 Bot 隔离、面板实例键同一把钥匙）；
- 账号（self_id）**不再**是 scope：按账号配的默认角色不再被采纳；
- 同一账号挂在多个平台实例上时，各实例互不串台；
- QQ 与设备在**同一实例**下解析到同一会话。
"""

from __future__ import annotations

import asyncio
import unittest

import support_companion_core  # noqa: F401  (sys.path 注入)
from support_companion_core import (
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    make_app,
    make_qq_event,
    make_role,
)


class QQScopeTests(CompanionCase):
    def test_scope_is_platform_instance_not_bot_account(self) -> None:
        """平台实例 ID 与账号不同：按实例配的角色能接管，scope 记的是实例 ID。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app, scope_id=PLATFORM_ID)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )

            event = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="在吗",
                platform_id=PLATFORM_ID,
            )
            results = [item async for item in app.qq.handle_event(event)]

            self.assertEqual(len(results), 1)
            self.assertEqual(runner.model_calls, 1)
            turn_id = event.get_extra("denia_companion_turn_id")
            record = app.ledger.get_by_turn(turn_id)
            # 回合归属记的是**平台实例 ID**，不是账号
            self.assertEqual(record["scope_id"], PLATFORM_ID)
            self.assertNotEqual(record["scope_id"], BOT_ACCOUNT)
            self.assertEqual(event.get_extra("denia_scope_id"), PLATFORM_ID)
            self.assertTrue(record["conversation_id"].startswith(f"{PLATFORM_ID}|"))

        asyncio.run(run())

    def test_account_keyed_default_character_is_not_used(self) -> None:
        """按机器人账号配的默认角色不再被采纳（账号不是实例键）。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app, scope_id=PLATFORM_ID)
            await app.configure(
                {"enabled": True, "default_characters": {BOT_ACCOUNT: role.character_id}}
            )

            event = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="在吗",
                platform_id=PLATFORM_ID,
            )
            results = [item async for item in app.qq.handle_event(event)]

            self.assertEqual(results, [])
            self.assertEqual(runner.model_calls, 0)
            self.assertFalse(event.call_llm)

        asyncio.run(run())

    def test_same_account_two_instances_stay_isolated(self) -> None:
        """同一个机器人账号挂在两个平台实例上：各自接管自己的角色。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            first = await make_role(app, scope_id=PLATFORM_ID, display_name="一号机")
            second = await make_role(app, scope_id="qq_bot_two", display_name="二号机")
            await app.configure({
                "enabled": True,
                "default_characters": {
                    PLATFORM_ID: first.character_id,
                    "qq_bot_two": second.character_id,
                },
            })

            event_a = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="一号机",
                platform_id=PLATFORM_ID,
            )
            event_b = make_qq_event(
                self_id=BOT_ACCOUNT, sender_id="10001", text="二号机",
                platform_id="qq_bot_two",
            )
            results_a = [item async for item in app.qq.handle_event(event_a)]
            results_b = [item async for item in app.qq.handle_event(event_b)]

            self.assertEqual(len(results_a), 1)
            self.assertEqual(len(results_b), 1)
            record_a = app.ledger.get_by_turn(event_a.get_extra("denia_companion_turn_id"))
            record_b = app.ledger.get_by_turn(event_b.get_extra("denia_companion_turn_id"))
            self.assertEqual(record_a["scope_id"], PLATFORM_ID)
            self.assertEqual(record_b["scope_id"], "qq_bot_two")
            self.assertEqual(record_a["character_id"], first.character_id)
            self.assertEqual(record_b["character_id"], second.character_id)
            # 两个实例的会话互不混淆
            self.assertNotEqual(record_a["conversation_id"], record_b["conversation_id"])

        asyncio.run(run())

    def test_device_and_qq_share_one_instance_scope(self) -> None:
        """设备与 QQ 用同一实例 scope 时共享同一会话（设备绑的是实例不是账号）。"""

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app, scope_id=PLATFORM_ID)
            device_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            self.assertTrue(device_actor.conversation_id.startswith(f"{PLATFORM_ID}|"))

        asyncio.run(run())

    def test_missing_platform_instance_id_hands_back(self) -> None:
        """取不到平台实例 ID：归属不明，不接管（绝不回落成公共实例）。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app, scope_id=PLATFORM_ID)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )

            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            # 模拟"平台实现没给实例 ID"：两个取值口都拿不到
            event.get_platform_id = lambda: ""
            event.platform_id = ""
            results = [item async for item in app.qq.handle_event(event)]

            self.assertEqual(results, [])
            self.assertEqual(runner.model_calls, 0)
            self.assertFalse(event.call_llm)

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
