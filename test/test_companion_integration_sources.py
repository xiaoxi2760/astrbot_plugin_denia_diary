"""B 侧工具源与上下文源测试（DiaryToolSource / DiaryContextSource）。

- 工具源按会话形态给出获准工具（真实 SDK ToolSet 形状），工具调用真实写日记；
- 内核记录形状归一化（dict / dataclass 两种形状都收）。
接线与生命周期测试在 test_companion_integration_wiring.py。
"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest

from support import TmpDirCase  # noqa: F401
from test_main import PluginCase, _FakeEvent

from integration.companion_sources import DiaryContextSource, DiaryToolSource, session_from_actor
from support_companion_app import FakeCompanionApplication

MODULE = "plugin_under_test.adapters.companion.bootstrap"


def install_fake_kernel() -> dict:
    """把 Fake 内核工厂塞进插件的包路径（只在测试进程内，生产路径不经过这里）。"""
    holder = {"app": FakeCompanionApplication(), "configs": []}

    async def create_application(*, context, data_root, config, context_source=None, tool_source=None, grant_checker=None, scope_resolver=None):
        app = holder["app"]
        app.context = context
        app.data_root = str(data_root)
        app.context_source = context_source
        app.tool_source = tool_source
        holder["configs"].append(dict(config or {}))
        await app.configure(config or {})
        return app

    module = types.ModuleType(MODULE)
    module.create_application = create_application
    sys.modules[MODULE] = module
    return holder


def kernel_config(**overrides) -> dict:
    base = {
        "enabled": True,
        "provider_id": "",
        "default_characters": {"personal": "char_a"},
        "max_tool_steps": 8,
        "turn_timeout_seconds": 90,
    }
    base.update(overrides)
    return base


class CompanionWiringCase(PluginCase):
    def plugin(self, **extra):
        return self.make_plugin({
            "love_peers": ["10001"],
            "life": {"enabled": False},
            "companion": kernel_config(**extra),
        })


class ToolSourceTests(CompanionWiringCase):
    def test_private_actor_gets_all_tools_group_gets_subset(self):
        async def run():
            install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            app = plugin._companion.app
            role = await app.roles.create("personal", {"display_name": "达妮娅"})
            private = await app.actors.for_subject("personal", role["character_id"], "10001", channel="device")
            group = await app.actors.for_subject(
                "personal", role["character_id"], "10001", channel="device",
                conversation_kind="group", group_id="555")
            source = plugin._companion._tool_source
            private_tools = await source.tools_for(private, "turn_tool_1")
            group_tools = await source.tools_for(group, "turn_tool_2")

            def names(tool_set):
                return set(tool_set.names())

            self.assertIn("diary_read", names(private_tools))
            self.assertIn("diary_write", names(private_tools))
            self.assertIn("sleep_check", names(private_tools))
            self.assertNotIn("diary_read", names(group_tools))
            self.assertNotIn("sleep_check", names(group_tools))
            self.assertIn("diary_write", names(group_tools))
            self.assertIn("note_add", names(group_tools))
        asyncio.run(run())

    def test_tool_invocation_writes_diary_through_body(self):
        async def run():
            install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            app = plugin._companion.app
            role = await app.roles.create("personal", {"display_name": "达妮娅"})
            actor = await app.actors.for_subject("personal", role["character_id"], "10001", channel="device")
            source = plugin._companion._tool_source
            tool_set = await source.tools_for(actor, "turn_tool_3")
            tool = tool_set.get_tool("diary_write")
            self.assertIsNotNone(tool)
            outcome = await tool.call(None, text="今天陪她看了星星", mood="安静")
            self.assertIn("写好了", str(outcome))
            session = session_from_actor(actor)
            read_back = plugin._bound_runtime().diary.read_for(session, tail=5, now=plugin._now())
            self.assertTrue(read_back.get("ok"))
            self.assertIn("看了星星", str(read_back.get("text")))
        asyncio.run(run())


class RealKernelSmokeTests(TmpDirCase):
    """真实 A 内核冒烟：无需宿主 context 也能装配（A 的契约允许 context=None 进内存历史）。"""

    def test_real_create_application_boots_from_empty_root(self):
        async def run():
            from adapters.companion.bootstrap import create_application
            root = self.root / "companion"
            app = await create_application(context=None, data_root=root, config=kernel_config())
            try:
                from integration.companion import record_to_dict  # noqa: PLC0415
                role = record_to_dict(await app.roles.create("personal", {"display_name": "达妮娅"}))
                self.assertTrue(role["character_id"])
                actor = record_to_dict(await app.actors.for_subject(
                    "personal", role["character_id"], "10001", channel="qq"))
                self.assertTrue(actor["conversation_id"])
            finally:
                await app.close()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
