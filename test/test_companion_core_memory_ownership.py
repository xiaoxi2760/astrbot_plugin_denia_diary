"""记忆归属与部分更新回归（验收 A3）。

原缺陷两处：
1. update/archive/restore 的唯一闸门是"可见性"，而 ``visibility="character"``
   对**任何**主体都可见 → B 能归档/恢复/改写 A 的记忆（归属仍是 A）。
2. 更新的清洗函数给未传字段补默认值 → 只传 ``{"visibility": ...}`` 时正文被
   补成空串，一句"只改可见性"把内容抹了。

这里钉住：
- **读可见 ≠ 写归属**：共享只放开读，非所有者改写/归档/恢复一律 forbidden；
- update 只处理**显式传入**的字段，未传的字段（含正文、来源、可见性）原样保留；
- 空正文、未知字段、来源改写都是明确错误，不静默改数据；
- revision 冲突照旧生效。
"""

from __future__ import annotations

import asyncio
import unittest

import support_companion_core  # noqa: F401  (sys.path 注入)
from core.companion import errors
from core.companion.memories import MemoryService
from core.companion.types import Actor
from support_companion_core import CompanionCase


def actor(subject: str) -> Actor:
    return Actor(
        "qq_bot", "chr_owner", subject,
        f"qq_bot|chr_owner|private|{subject}", "private", None, "qq", ("chat",),
    )


class MemoryOwnershipTests(CompanionCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = MemoryService(self.root / "data")
        self.owner = actor("owner_A")
        self.other = actor("other_B")

    def test_shared_memory_is_readable_by_other_subject(self) -> None:
        """共享记忆：别的获准主体**能读**。"""

        async def run():
            shared = await self.service.create(
                self.owner, {"text": "A 的共享记忆", "visibility": "character"}
            )
            found = await self.service.get_visible(self.other, shared.memory_id)
            self.assertIsNotNone(found)
            self.assertEqual(found.text, "A 的共享记忆")
            hits = await self.service.search(self.other, "共享")
            self.assertEqual(len(hits), 1)

        asyncio.run(run())

    def test_other_subject_cannot_write_shared_memory(self) -> None:
        """共享只放开读：B 不能改写/归档/恢复 A 的记忆。"""

        async def run():
            shared = await self.service.create(
                self.owner, {"text": "A 的共享记忆", "visibility": "character"}
            )
            for action in ("update", "archive", "restore"):
                with self.assertRaises(errors.CompanionError) as caught:
                    if action == "update":
                        await self.service.update(
                            self.other, shared.memory_id,
                            {"text": "B 改写的内容"}, shared.revision,
                        )
                    else:
                        await getattr(self.service, action)(
                            self.other, shared.memory_id, shared.revision,
                        )
                self.assertEqual(caught.exception.code, "forbidden", action)

            # 归属与内容都没被动过
            current = await self.service.get_visible(self.owner, shared.memory_id)
            self.assertEqual(current.text, "A 的共享记忆")
            self.assertFalse(current.archived)
            self.assertEqual(current.subject_id, "owner_A")
            self.assertEqual(current.revision, shared.revision)

        asyncio.run(run())

    def test_owner_can_update_own_shared_memory(self) -> None:
        """归属主体本人照常能改自己的记忆。"""

        async def run():
            shared = await self.service.create(
                self.owner, {"text": "A 的共享记忆", "visibility": "character"}
            )
            updated = await self.service.update(
                self.owner, shared.memory_id, {"text": "A 自己改的"}, shared.revision,
            )
            self.assertEqual(updated.text, "A 自己改的")
            self.assertEqual(updated.revision, shared.revision + 1)

        asyncio.run(run())

    def test_partial_update_keeps_unspecified_fields(self) -> None:
        """只改可见性：正文、来源、归属都原样保留。"""

        async def run():
            created = await self.service.create(
                self.owner, {"text": "不该被清空的内容", "source": "user"},
            )
            updated = await self.service.update(
                self.owner, created.memory_id, {"visibility": "character"}, created.revision,
            )
            self.assertEqual(updated.text, "不该被清空的内容")
            self.assertEqual(updated.source, "user")
            self.assertEqual(updated.visibility, "character")
            self.assertEqual(updated.subject_id, "owner_A")
            self.assertEqual(updated.revision, created.revision + 1)

        asyncio.run(run())

    def test_empty_text_update_is_rejected(self) -> None:
        """显式传空正文 = 明确错误，不是"默默清空"。"""

        async def run():
            created = await self.service.create(self.owner, {"text": "原内容"})
            with self.assertRaises(errors.CompanionError) as caught:
                await self.service.update(
                    self.owner, created.memory_id, {"text": "   "}, created.revision,
                )
            self.assertEqual(caught.exception.code, "invalid_request")
            current = await self.service.get_visible(self.owner, created.memory_id)
            self.assertEqual(current.text, "原内容")

        asyncio.run(run())

    def test_empty_changes_is_rejected(self) -> None:
        async def run():
            created = await self.service.create(self.owner, {"text": "原内容"})
            with self.assertRaises(errors.CompanionError) as caught:
                await self.service.update(
                    self.owner, created.memory_id, {}, created.revision,
                )
            self.assertEqual(caught.exception.code, "invalid_request")

        asyncio.run(run())

    def test_source_is_not_updatable(self) -> None:
        async def run():
            created = await self.service.create(self.owner, {"text": "原内容"})
            with self.assertRaises(errors.CompanionError) as caught:
                await self.service.update(
                    self.owner, created.memory_id, {"source": "model"}, created.revision,
                )
            self.assertEqual(caught.exception.code, "invalid_request")

        asyncio.run(run())

    def test_revision_conflict_still_enforced(self) -> None:
        async def run():
            created = await self.service.create(self.owner, {"text": "原内容"})
            with self.assertRaises(errors.CompanionError) as caught:
                await self.service.update(
                    self.owner, created.memory_id, {"text": "改"}, created.revision + 5,
                )
            self.assertEqual(caught.exception.code, "conflict")

        asyncio.run(run())

    def test_owner_fields_cannot_be_forged(self) -> None:
        async def run():
            with self.assertRaises(errors.CompanionError) as caught:
                await self.service.create(
                    self.owner, {"text": "伪造归属", "subject_id": "someone_else"},
                )
            self.assertEqual(caught.exception.code, "invalid_request")

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
