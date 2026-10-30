"""角色与身份测试：空数据启动、revision 冲突、改名不分裂会话、隔离与权限名单。"""

from __future__ import annotations

import asyncio
import unittest

from support_companion_core import (
    PLATFORM_ID,
    CompanionCase,
    make_app,
    make_role,
)


class RoleLifecycleTests(CompanionCase):
    def test_empty_start_and_create(self) -> None:
        """空数据根启动：无角色、无记忆、无回合；创建后立即可用。"""
        root = self.root
        self.assertFalse((root / "data").exists() and any((root / "data").iterdir()))

        async def run():
            app, runner, _ = await make_app(root, config={"enabled": True})
            roles = await app.roles.list(PLATFORM_ID)
            self.assertEqual(roles, [])
            role = await make_role(app)
            self.assertTrue(role.character_id.startswith("chr_"))
            self.assertEqual(role.revision, 1)
            self.assertTrue(role.enabled)
            fetched = await app.roles.get(PLATFORM_ID, role.character_id)
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched.display_name, "达妮娅")

        asyncio.run(run())

    def test_character_id_stable_across_restart(self) -> None:
        """角色 id 服务端生成且持久；重启（重建应用）后不变。"""

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            first_id = role.character_id

            app2, _, _ = await make_app(self.root)
            again = await app2.roles.get(PLATFORM_ID, first_id)
            self.assertIsNotNone(again)
            self.assertEqual(again.display_name, "达妮娅")

        asyncio.run(run())

    def test_update_bumps_revision_and_conflict_rejected(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)

            updated = await app.roles.update(
                PLATFORM_ID, role.character_id,
                {"style_text": "更简短。"}, expected_revision=role.revision,
            )
            self.assertEqual(updated.revision, role.revision + 1)
            self.assertEqual(updated.style_text, "更简短。")

            with self.assertRaises(Exception) as ctx:
                await app.roles.update(
                    PLATFORM_ID, role.character_id,
                    {"style_text": "第三次改。"}, expected_revision=role.revision,
                )
            self.assertEqual(getattr(ctx.exception, "code"), "conflict")

        asyncio.run(run())

    def test_rename_keeps_identity_and_history_key(self) -> None:
        """改名/换风格不改变角色身份；conversation_id 不随之分裂。"""

        async def run():
            from core.companion.actors import build_conversation_id

            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            before_id = build_conversation_id(
                scope_id=PLATFORM_ID, character_id=role.character_id,
                conversation_kind="private", subject_id="10001", group_id=None,
            )

            renamed = await app.roles.update(
                PLATFORM_ID, role.character_id,
                {"display_name": "小娅", "style_text": "活泼一点。"},
                expected_revision=role.revision,
            )
            self.assertEqual(renamed.character_id, role.character_id)
            after_id = build_conversation_id(
                scope_id=PLATFORM_ID, character_id=renamed.character_id,
                conversation_kind="private", subject_id="10001", group_id=None,
            )
            self.assertEqual(before_id, after_id)

        asyncio.run(run())

    def test_disable_blocks_new_turns(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )

            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": False},
                expected_revision=role.revision,
            )
            from core.companion import errors

            with self.assertRaises(errors.CompanionError) as ctx:
                await app.chat.execute(actor, "req-disable-1", "你好")
            self.assertEqual(ctx.exception.code, "forbidden")
            self.assertEqual(runner.model_calls, 0)

            # 重新启用后恢复
            fresh = await app.roles.get(PLATFORM_ID, role.character_id)
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": True},
                expected_revision=fresh.revision,
            )
            turn = await app.chat.execute(actor, "req-disable-2", "你好")
            self.assertEqual(turn.status, "completed")

        asyncio.run(run())

    def test_scope_isolation(self) -> None:
        """实例（scope）隔离：A 实例的角色对 B 实例不可见。"""

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app, scope_id="bot-a")
            found = await app.roles.get("bot-b", role.character_id)
            self.assertIsNone(found)
            listed = await app.roles.list("bot-b")
            self.assertEqual(listed, [])

        asyncio.run(run())


class ActorResolutionTests(CompanionCase):
    def test_private_shared_between_qq_and_device(self) -> None:
        """同一实例/角色/主体的私聊：QQ 与设备解析到同一 conversation_id。"""

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            qq_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            device_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            self.assertEqual(qq_actor.conversation_id, device_actor.conversation_id)
            # 会话键里**不含渠道**（否则 QQ 与设备会裂成两个会话）
            self.assertNotIn("|device|", qq_actor.conversation_id)
            self.assertIn("|private|", qq_actor.conversation_id)

        asyncio.run(run())

    def test_group_independent_from_private(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            private = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            group_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001",
                channel="qq", conversation_kind="group", group_id="g1",
            )
            group_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001",
                channel="qq", conversation_kind="group", group_id="g2",
            )
            self.assertNotEqual(private.conversation_id, group_a.conversation_id)
            self.assertNotEqual(group_a.conversation_id, group_b.conversation_id)
            self.assertEqual(group_a.group_id, "g1")

        asyncio.run(run())

    def test_missing_group_id_rejected(self) -> None:
        from core.companion import errors

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001",
                    channel="qq", conversation_kind="group",
                )
            self.assertEqual(ctx.exception.code, "invalid_request")

        asyncio.run(run())

    def test_missing_role_and_disabled_role_rejected(self) -> None:
        from core.companion import errors

        async def run():
            app, _, _ = await make_app(self.root)
            with self.assertRaises(errors.CompanionError) as missing:
                await app.actors.for_subject(
                    PLATFORM_ID, "chr_nope", "10001", channel="device"
                )
            self.assertEqual(missing.exception.code, "not_found")

            role = await make_role(app)
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": False},
                expected_revision=role.revision,
            )
            with self.assertRaises(errors.CompanionError) as disabled:
                await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="device"
                )
            self.assertEqual(disabled.exception.code, "forbidden")

        asyncio.run(run())

    def test_chat_roster_and_intimate_lists_separate(self) -> None:
        """权限名单放行聊天但给不了亲密；亲密名单不赋予管理员式全权。"""

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            await app.access.set_chat_roster(PLATFORM_ID, ["10001", "10002"])
            await app.access.set_intimate_subjects(PLATFORM_ID, ["10002"])

            allowed = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            self.assertEqual(list(allowed.permissions), ["chat"])

            intimate = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            self.assertIn("intimate", intimate.permissions)
            self.assertNotIn("intimate", allowed.permissions)

            from core.companion import errors

            with self.assertRaises(errors.CompanionError) as denied:
                await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "99999", channel="qq"
                )
            self.assertEqual(denied.exception.code, "forbidden")

            # "清空名单"有两种含义，必须分得开（验收：未配置 ≠ 已配置为空）：
            #   set_chat_roster(scope, []) ＝**已配置为空**＝谁都不许聊；
            #   clear_chat_roster(scope)    ＝恢复**未配置**＝放行。
            await app.access.set_chat_roster(PLATFORM_ID, [])
            with self.assertRaises(errors.CompanionError) as locked:
                await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "99999", channel="qq"
                )
            self.assertEqual(locked.exception.code, "forbidden")

            await app.access.clear_chat_roster(PLATFORM_ID)
            anyone = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "99999", channel="qq"
            )
            self.assertEqual(list(anyone.permissions), ["chat"])

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
