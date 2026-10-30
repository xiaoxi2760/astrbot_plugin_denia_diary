"""B 侧接线测试：main.py ↔ 陪伴内核（先 Fake 替身，再真实内核冒烟）。

覆盖《任务书二》的并行验证点：
- 无内核时状态明确（unavailable + 原因），设备聊天以契约错误码拒绝，事件不接管；
- initialize 装配内核（先 Fake 替身），注入 context_source / tool_source，转发
  qq.handle_event，terminate 时 close；
- 旧日记钩子识别 ``denia_companion_turn_id`` 后整轮退出，不重复 prepare / 记账；
- context_source 的 prepare / completed 去重（同一回合重复调用不重复记账）；
- 真实 A 内核（adapters/companion）从空数据根冒烟启动。
"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest

from support import TmpDirCase  # noqa: F401
from test_main import PluginCase, _FakeEvent

from integration.companion_sources import DiaryContextSource, DiaryToolSource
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


class KernelGateTests(CompanionWiringCase):
    def test_without_kernel_new_chat_is_refused_with_reason(self):
        async def run():
            # 本机已装真实内核包：把工厂模块指成 None 模拟"内核缺失"（ImportError 路径）。
            # 两个解析点（包内相对导入 / 顶层导入）都要挡住。
            saved_pkg = sys.modules.get(MODULE)
            saved_top = sys.modules.get("adapters.companion.bootstrap")
            sys.modules[MODULE] = None
            sys.modules["adapters.companion.bootstrap"] = None
            try:
                plugin = self.plugin()
                await plugin.initialize()
            finally:
                for name, saved in ((MODULE, saved_pkg), ("adapters.companion.bootstrap", saved_top)):
                    if saved is None:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = saved
            self.assertEqual(plugin._companion.state, "unavailable")
            self.assertIn("adapters.companion", plugin._companion.reason)
            with self.assertRaises(Exception) as caught:  # noqa: B017 - 跨副本类，按 code 断言
                plugin._companion.require_app()
            self.assertEqual(getattr(caught.exception, "code", ""), "unavailable")
            relayed = [item async for item in plugin._companion.relay_event(_FakeEvent())]
            self.assertEqual(relayed, [])
            await plugin.terminate()
        asyncio.run(run())

    def test_kernel_starts_with_fake_factory_and_receives_sources(self):
        async def run():
            holder = install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            self.assertEqual(plugin._companion.state, "ready")
            app = holder["app"]
            # 插件装在 plugin_under_test 包下：类型是另一份副本，按类名断言
            self.assertEqual(type(app.context_source).__name__, "DiaryContextSource")
            self.assertEqual(type(app.tool_source).__name__, "DiaryToolSource")
            self.assertTrue(str(app.data_root).endswith("companion"))
            self.assertEqual(holder["configs"][-1]["default_characters"], {"personal": "char_a"})
            self.assertEqual(holder["configs"][-1]["max_tool_steps"], 8)
            await plugin.terminate()
            self.assertTrue(holder["app"].closed)
        asyncio.run(run())

    def test_disabled_config_stays_unavailable_with_reason(self):
        async def run():
            plugin = self.plugin(enabled=False)
            await plugin.initialize()
            self.assertEqual(plugin._companion.state, "unavailable")
            self.assertIn("companion.enabled", plugin._companion.reason)
            await plugin.terminate()
        asyncio.run(run())

    def test_settings_hot_apply_reaches_kernel_configure(self):
        async def run():
            install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            await plugin._companion.configure()
            self.assertEqual(plugin._companion.state, "ready")
            # 关掉开关后热应用：内核收到新配置（enable=False），门状态与原因可见
            updated = dict(plugin.config)
            updated["companion"] = kernel_config(enabled=False)
            await plugin._apply_settings_unlocked(updated, applied=[])
            self.assertEqual(plugin._companion.app.config["enabled"], False)
        asyncio.run(run())


class RelayAndDedupTests(CompanionWiringCase):
    def test_relay_forwards_takeover_events_and_marks_extra(self):
        async def run():
            holder = install_fake_kernel()
            app = holder["app"]
            app.qq.takeover_subjects = frozenset({"10001"})
            app.qq.replies = ["（测试回复）"]
            stopped = []
            event = _FakeEvent("personal:FriendMessage:10001", sender_id="10001", message_str="在吗")
            event.stop_event = lambda: stopped.append(True)
            plugin = self.plugin()
            await plugin.initialize()
            results = [item async for item in plugin._companion.relay_event(event)]
            self.assertEqual([r["text"] for r in results], ["（测试回复）"])
            self.assertTrue(stopped)
            self.assertTrue(event.get_extra("denia_companion_turn_id"))
            other = _FakeEvent("personal:FriendMessage:20002", sender_id="20002", message_str="在吗")
            self.assertEqual([item async for item in plugin._companion.relay_event(other)], [])
            self.assertFalse(other.get_extra("denia_companion_turn_id"))
        asyncio.run(run())

    def test_old_diary_hook_exits_on_companion_turn(self):
        async def run():
            install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            runtime = plugin._bound_runtime()
            touches = []
            original_touch = runtime.affinity.touch

            async def counting_touch(session, **kwargs):
                touches.append(session.person_id())
                return await original_touch(session, **kwargs)

            runtime.affinity.touch = counting_touch
            event = _FakeEvent("personal:FriendMessage:10001", sender_id="10001", message_str="晚安")
            event.set_extra("denia_companion_turn_id", "turn_kernel_1")
            req = types.SimpleNamespace(system_prompt="", extra_user_content_parts=[])
            await plugin.inject_diary_hint(event, req)
            self.assertEqual(req.extra_user_content_parts, [])
            self.assertEqual(touches, [])
            # 对照组：没有内核标记的同一事件，旧钩子照常记账一次
            plain = _FakeEvent("personal:FriendMessage:10001", sender_id="10001", message_str="晚安")
            await plugin.inject_diary_hint(plain, req)
            self.assertEqual(touches, ["10001"])
        asyncio.run(run())

    def test_prepare_and_completed_are_deduplicated_per_turn(self):
        async def run():
            holder = install_fake_kernel()
            plugin = self.plugin()
            await plugin.initialize()
            runtime = plugin._bound_runtime()
            app = holder["app"]
            role = await app.roles.create("personal", {"display_name": "达妮娅"})
            actor = await app.actors.for_subject("personal", role["character_id"], "10001", channel="device")
            source = app.context_source
            touches = []
            original_touch = runtime.affinity.touch

            async def counting_touch(session, **kwargs):
                touches.append(session.person_id())
                return await original_touch(session, **kwargs)

            runtime.affinity.touch = counting_touch
            first = await source.prepare(actor, "request_0001", "今天好累")
            again = await source.prepare(actor, "request_0001", "今天好累")
            self.assertEqual(first, again)
            self.assertEqual(first.get("text"), again.get("text"))
            self.assertEqual(touches, ["10001"])  # 记账恰好一次
            result = await app.chat.execute(actor, "request_0001", "今天好累")
            await source.completed(actor, result)
            await source.completed(actor, result)
            self.assertEqual(source._completed_seen, {result["turn_id"]})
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
