"""记忆测试：来源、可见范围、更正/归档/恢复、归档后不复活、跨主体拒绝。"""

from __future__ import annotations

import asyncio
import unittest

import support_companion_core  # noqa: F401  (sys.path 注入)
from core.companion import errors
from support_companion_core import (
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    make_actor,
    make_app,
    make_role,
)


class MemoryCrudTests(CompanionCase):
    def test_create_update_archive_restore_with_revision(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)

            memory = await app.memories.create(
                actor, {"text": "主人喜欢在深夜写代码", "source": "user"}
            )
            self.assertEqual(memory.revision, 1)
            self.assertEqual(memory.source, "user")
            self.assertEqual(memory.visibility, "subject")
            self.assertFalse(memory.archived)

            updated = await app.memories.update(
                actor, memory.memory_id,
                {"text": "主人喜欢在深夜写 Rust"}, memory.revision,
            )
            self.assertEqual(updated.text, "主人喜欢在深夜写 Rust")
            self.assertEqual(updated.revision, 2)

            archived = await app.memories.archive(
                actor, memory.memory_id, updated.revision
            )
            self.assertTrue(archived.archived)
            self.assertEqual(archived.revision, 3)

            restored = await app.memories.restore(
                actor, memory.memory_id, archived.revision
            )
            self.assertFalse(restored.archived)
            self.assertEqual(restored.revision, 4)

        asyncio.run(run())

    def test_revision_conflict_and_archived_update_rejected(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            memory = await app.memories.create(actor, {"text": "怕打雷"})

            with self.assertRaises(errors.CompanionError) as conflict:
                await app.memories.update(
                    actor, memory.memory_id, {"text": "x"}, memory.revision + 5
                )
            self.assertEqual(conflict.exception.code, "conflict")

            archived = await app.memories.archive(
                actor, memory.memory_id, memory.revision
            )
            with self.assertRaises(errors.CompanionError) as frozen:
                await app.memories.update(
                    actor, memory.memory_id, {"text": "y"}, archived.revision
                )
            self.assertEqual(frozen.exception.code, "conflict")

        asyncio.run(run())

    def test_owner_fields_from_record_rejected(self) -> None:
        """归属字段不能由调用方指认（越权防护）。"""

        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.memories.create(
                    actor,
                    {"text": "x", "subject_id": "别人", "visibility": "character"},
                )
            self.assertEqual(ctx.exception.code, "invalid_request")

        asyncio.run(run())

    def test_public_visibility_rejected(self) -> None:
        """不存在 public 回落：显式请求 public 直接拒绝。"""

        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.memories.create(
                    actor, {"text": "x", "visibility": "public"}
                )
            self.assertEqual(ctx.exception.code, "invalid_request")

        asyncio.run(run())

    def test_disabled_role_denies_memory_access(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            role = await app.roles.get(PLATFORM_ID, actor.character_id)
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": False},
                expected_revision=role.revision,
            )
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.memories.search(actor, "任何")
            self.assertEqual(ctx.exception.code, "forbidden")

        asyncio.run(run())


class MemoryVisibilityTests(CompanionCase):
    def test_subject_memory_hidden_from_other_subject(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            actor_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            actor_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            await app.memories.create(
                actor_a, {"text": "A 的生日是五月", "source": "user"}
            )
            self.assertEqual(len(await app.memories.search(actor_a, "生日"), ), 1)
            self.assertEqual(await app.memories.search(actor_b, "生日"), [])

        asyncio.run(run())

    def test_character_visibility_shared_but_explicit(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            actor_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            actor_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            other_scope_actor = await app.actors.for_subject(
                "bot-b", (await make_role(app, scope_id="bot-b")).character_id,
                "10001", channel="qq",
            )
            await app.memories.create(
                actor_a,
                {"text": "她的口头禅是『嗯呐』", "source": "model", "visibility": "character"},
            )
            self.assertEqual(len(await app.memories.search(actor_b, "口头禅")), 1)
            # 其他实例的同类主体也读不到（实例隔离优先）
            self.assertEqual(await app.memories.search(other_scope_actor, "口头禅"), [])

        asyncio.run(run())

    def test_cross_instance_read_denied_no_public_fallback(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor_a = await make_actor(app, scope_id=PLATFORM_ID, subject_id="10001")
            await app.memories.create(actor_a, {"text": "只属于这个实例"})
            # 手工构造一个"该实例下没有此角色"的身份：拒绝访问，不回落 public
            from core.companion.types import Actor

            ghost = Actor(
                scope_id="ghost",
                character_id="chr_missing",
                subject_id="10001",
                conversation_id="ghost|chr_missing|private|10001",
                conversation_kind="private",
                group_id=None,
                channel="qq",
                permissions=("chat",),
            )
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.memories.search(ghost, "只属于")
            self.assertEqual(ctx.exception.code, "not_found")

        asyncio.run(run())


class MemoryResurrectionTests(CompanionCase):
    def test_archived_memory_not_rewritten_by_stale_task(self) -> None:
        """归档后，旧后台任务的写回必须失败：记忆保持归档，不复活。"""

        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            memory = await app.memories.create(actor, {"text": "约定周日去书店"})
            await app.memories.archive(actor, memory.memory_id, memory.revision)

            # 模拟旧后台任务仍持有旧 memory_id 尝试 update
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.memories.update(
                    actor, memory.memory_id, {"text": "改成周六"}, memory.revision
                )
            self.assertEqual(ctx.exception.code, "conflict")

            hits = await app.memories.search(actor, "书店")
            self.assertEqual(hits, [])  # 归档记忆不进召回
            restored_view = await app.memories.search(
                actor, "书店", include_archived=True
            )
            self.assertEqual(len(restored_view), 1)
            self.assertTrue(restored_view[0].archived)
            self.assertEqual(restored_view[0].text, "约定周日去书店")  # 未被改写

        asyncio.run(run())

    def test_model_memory_tool_write_and_recall(self) -> None:
        """模型侧记忆工具（写 → 召回 → 更正）端到端；撤销的回合拒绝写。"""
        from adapters.companion.hostbridge import build_memory_tools
        from core.companion import errors

        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)

            async def noop_guard(a, turn_id):
                return None

            tools = {
                tool.name: tool
                for tool in build_memory_tools(
                    app.memories, actor, "turn_test", noop_guard
                )
            }
            import json

            save = await tools["memory_save"].call(
                None, text="主人对花粉过敏", shared=False
            )
            self.assertTrue(json.loads(save)["ok"])
            self.assertTrue(tools["memory_save"].denia_write)
            self.assertFalse(tools["memory_recall"].denia_write)

            recall = json.loads(
                await tools["memory_recall"].call(None, query="花粉")
            )
            self.assertEqual(len(recall["memories"]), 1)
            memory_id = recall["memories"][0]["memory_id"]

            correct = json.loads(
                await tools["memory_correct"].call(
                    None, memory_id=memory_id, text="主人对尘螨过敏"
                )
            )
            self.assertTrue(correct["ok"], correct)

            hits = await app.memories.search(actor, "尘螨")
            self.assertEqual(hits[0].text, "主人对尘螨过敏")

            # 回合已被撤销（guard 拒绝）→ 写工具拒绝执行
            async def revoked_guard(a, turn_id):
                raise errors.conflict("回合已撤销")

            revoked_tools = {
                tool.name: tool
                for tool in build_memory_tools(
                    app.memories, actor, "turn_revoked", revoked_guard
                )
            }
            denied = json.loads(
                await revoked_tools["memory_save"].call(None, text="不该写入")
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(
                [m.text for m in await app.memories.search(actor, "不该写入")],
                [],
            )

        asyncio.run(run())

    def test_digest_for_prompt_uses_recency_when_no_query(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            await app.memories.create(actor, {"text": "第一条"})
            await app.memories.create(actor, {"text": "第二条"})
            digest = await app.memories.digest_for_prompt(actor, query="")
            self.assertIn("第一条", digest)
            self.assertIn("第二条", digest)

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
