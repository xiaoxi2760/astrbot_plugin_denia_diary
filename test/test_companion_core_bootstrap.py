"""装配工厂测试：契约对象齐全、configure 热应用、close 收敛、无旧核心依赖。"""

from __future__ import annotations

import asyncio
import inspect
import unittest
from pathlib import Path

import support_companion_core  # noqa: F401  (sys.path 注入)
from adapters.companion.bootstrap import create_application
from adapters.companion.errors import CompanionError as ExportedCompanionError
from core.companion import errors as core_errors
from core.companion.config import normalize_config
from support_companion_core import (
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    FakeContextSource,
    FakeRunner,
    FakeToolSource,
    make_actor,
    make_app,
    make_role,
)


class ContractSurfaceTests(CompanionCase):
    def test_factory_returns_all_contract_objects(self) -> None:
        async def run():
            app, runner, source = await make_app(self.root)
            for name in ("roles", "actors", "memories", "chat", "qq"):
                self.assertTrue(hasattr(app, name), f"缺少 {name}")
            self.assertTrue(callable(app.configure))
            self.assertTrue(callable(app.close))

            # roles 契约四方法
            for method in ("create", "list", "get", "update"):
                self.assertTrue(callable(getattr(app.roles, method)))
            # actors.for_subject
            self.assertTrue(callable(app.actors.for_subject))
            # chat 三方法
            for method in ("execute", "get_turn", "capabilities"):
                self.assertTrue(callable(getattr(app.chat, method)))
            # memories 五方法
            for method in ("search", "create", "update", "archive", "restore"):
                self.assertTrue(callable(getattr(app.memories, method)))
            # qq.handle_event 是 async generator 函数
            self.assertTrue(inspect.isasyncgenfunction(app.qq.handle_event))

        asyncio.run(run())

    def test_companion_error_exported_and_codes_fixed(self) -> None:
        self.assertIs(ExportedCompanionError, core_errors.CompanionError)
        self.assertEqual(
            core_errors.ERROR_CODES,
            (
                "invalid_request",
                "not_found",
                "forbidden",
                "conflict",
                "unavailable",
                "uncertain",
            ),
        )
        error = ExportedCompanionError("conflict", "修订冲突")
        self.assertEqual(error.code, "conflict")

    def test_context_source_and_tool_source_are_optional(self) -> None:
        """没有 context_source/tool_source 也能完整聊天（纯聊天 + 记忆）。"""

        async def run():
            app, runner, _ = await make_app(self.root, tool_source=FakeToolSource())
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-bare-1", "你好")
            self.assertEqual(turn.status, "completed")

        asyncio.run(run())


class ConfigureTests(CompanionCase):
    def test_configure_hot_applies_and_freezes_active_turns(self) -> None:
        """configure 热应用；运行中的回合不转向另一个角色。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            role_a = await make_role(app)
            role_b = await app.roles.create(
                PLATFORM_ID, {"display_name": "另一个角色"}
            )
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role_a.character_id}}
            )
            actor = await make_actor(app, character_id=role_a.character_id)

            release = asyncio.Event()
            original = runner.run_turn

            async def held(**kwargs):
                await release.wait()
                return await original(**kwargs)

            runner.run_turn = held
            task = asyncio.create_task(app.chat.execute(actor, "req-freeze-1", "你好"))
            await asyncio.sleep(0.02)

            # 运行中把默认角色换成 B 并提高步数
            await app.configure(
                {
                    "enabled": True,
                    "default_characters": {PLATFORM_ID: role_b.character_id},
                    "max_tool_steps": 9,
                }
            )
            release.set()
            turn = await task
            self.assertEqual(turn.status, "completed")
            self.assertEqual(turn.character_id, role_a.character_id)  # 没转向
            record = app.ledger.get_by_turn(turn.turn_id)
            self.assertEqual(record["character_revision"], 1)

            # 新事件按新配置解析到新角色（旧 actor 仍归属旧角色，不被偷换）
            from support_companion_core import make_qq_event

            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10002", text="你好")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(len(results), 1)
            record_b = app.ledger.get_by_turn(
                event.get_extra("denia_companion_turn_id")
            )
            self.assertEqual(record_b["character_id"], role_b.character_id)

        asyncio.run(run())

    def test_close_rejects_new_turns(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)
            await app.close()
            with self.assertRaises(core_errors.CompanionError) as ctx:
                await app.chat.execute(actor, "req-closed-1", "你好")
            self.assertEqual(ctx.exception.code, "unavailable")

        asyncio.run(run())

    def test_config_normalization_degrades_bad_values(self) -> None:
        config = normalize_config(
            {
                "enabled": "yes",
                "provider_id": 123,
                "default_characters": {"bot": "chr_ok", "": "skip", "bot2": 7},
                "max_tool_steps": -3,
                "turn_timeout_seconds": "abc",
            }
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.provider_id, "")
        self.assertEqual(config.default_characters, {"bot": "chr_ok"})
        self.assertEqual(config.max_tool_steps, 8)  # 非法回落默认
        self.assertEqual(config.turn_timeout_seconds, 90.0)


class NoLegacyDependencyTests(CompanionCase):
    def test_companion_code_has_no_legacy_or_chaite_references(self) -> None:
        """静态守卫：A 的代码不引用旧核心/云崽/Chaite 概念。"""
        plugin_root = Path(__file__).resolve().parents[1]
        banned = (
            "chat_preset",
            "sendMessageOption",
            "Chaite",
            "chaite",
            "yunying",
            "观测值",
            "好感度",
        )
        targets = list((plugin_root / "core" / "companion").rglob("*.py")) + list(
            (plugin_root / "adapters" / "companion").rglob("*.py")
        )
        self.assertTrue(len(targets) >= 10)
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for word in banned:
                self.assertNotIn(
                    word, text, f"{path.name} 不应出现旧核心概念: {word}"
                )

    def test_core_companion_imports_no_astrbot(self) -> None:
        """core/companion 保持零 astrbot import（_log.py 例外，沿用全仓规范）。"""
        plugin_root = Path(__file__).resolve().parents[1]
        for path in (plugin_root / "core" / "companion").rglob("*.py"):
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                self.assertFalse(
                    "astrbot" in stripped and "import" in stripped,
                    f"{path.name} 出现 astrbot import: {stripped}",
                )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
