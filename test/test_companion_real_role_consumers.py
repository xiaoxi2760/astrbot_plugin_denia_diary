"""二轮返工回归（2026-10-30 复验报告的 5 条剩余缺陷，插件侧）。

覆盖：

1. **P1-1 真实 Role 对象**：内核的角色是 dataclass（没有 ``.get``）。
   设备签发与日程规划都拿**真实角色对象**：
   - 签发不再抛 AttributeError，能签出一台一次性凭据设备；
   - 日程规划的 prompt 里带的是**这个角色自己的公开人设**，不是宿主默认人设。
2. **P1-2 默认单实例的实例身份**：面板、QQ、角色、设备必须用**同一把 scope 钥匙**。
   隔离关闭（默认单实例）时：面板的 scope 是 legacy 桶，QQ 事件也必须落到同一把钥匙，
   于是"建角色 → 选默认角色 → QQ 真的接管"成立；隔离开启时仍是平台实例 ID。
3. **P2-4 亲密对象名单是权威来源**：名单＝设置里的最亲密名单（love_peers），
   设备可选主体、签发资格、恋爱日记可见范围读的是**同一份**；
   亲密关系**不推导**聊天许可。

全部用合成内核 / 合成 Provider / 合成凭据，不联网、不碰用户真实配置。
"""
from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from types import SimpleNamespace

from integration.companion import kernel_config_of
from integration.companion_sources import DiaryContextSource, DiaryToolSource
from test_companion_joint_acceptance import SyntheticRunner, _QQEvent
from test_main import PluginCase

SCOPE = "personal"
SUBJECT = "10001"
SUBJECT_OTHER = "20002"
LEGACY_SCOPE = "__legacy__"
PERSONA_MARKER = "AUDIT_NEW_PERSONA_20261030"

KERNEL_CONFIG = {
    "enabled": True,
    "provider_id": "",
    "default_characters": {},
    "max_tool_steps": 4,
    "turn_timeout_seconds": 5,
}


class RealRoleConsumerTests(PluginCase):
    # -- 夹具 ---------------------------------------------------------------

    def plugin(self, **extra):
        return self.make_plugin({
            "love_peers": [SUBJECT],
            "life": {"enabled": False},
            "companion": dict(KERNEL_CONFIG),
            "pet_bridge": {"enabled": True},
            **extra,
        })

    async def boot_real_kernel(self, plugin, scope: str, *, display_name: str = "达妮娅",
                               persona_text: str = "联调人设"):
        """装**真实内核**（合成 runner），在指定 scope 下建一个角色。"""
        for name in ("plugin_under_test.adapters.companion.bootstrap",
                     "plugin_under_test.adapters.companion",
                     "plugin_under_test.adapters",
                     "adapters.companion.bootstrap",
                     "adapters.companion",
                     "adapters"):
            sys.modules.pop(name, None)
        bootstrap = importlib.import_module("plugin_under_test.adapters.companion.bootstrap")
        config = kernel_config_of(plugin._host_settings.companion)
        context_source = DiaryContextSource(plugin)
        tool_source = DiaryToolSource(plugin)
        app = await bootstrap.create_application(
            context=None,
            data_root=plugin.companion_data_root(),
            config={**config, "enabled": False},
            context_source=context_source,
            tool_source=tool_source,
            runner=SyntheticRunner(plugin),
            # 与生产接线一致：实例归属由宿主解析（面板/QQ/角色/设备同一把钥匙）
            scope_resolver=plugin._companion.resolve_event_scope,
        )
        role = await app.roles.create(scope, {"display_name": display_name, "persona_text": persona_text})
        await app.configure({**config, "default_characters": {scope: role.character_id}})
        plugin._companion._context_source = context_source
        plugin._companion._tool_source = tool_source
        plugin._companion._app = app
        plugin._companion.state = "ready"
        return app, role

    # -- P1-1：真实 Role 对象 ------------------------------------------------

    def test_device_issue_works_with_a_real_role_object(self):
        """设备签发读的是**真实角色对象**（dataclass）：能签出一次性凭据。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": True, "legacy_platform_id": SCOPE})
            await plugin.initialize()
            plugin._companion._app = None
            app, role = await self.boot_real_kernel(plugin, SCOPE)
            try:
                runtime = plugin._manager.resolve(SCOPE)
                with plugin._bind_runtime(runtime):
                    issued = await plugin.companion_device_issue({
                        "character_id": role.character_id,
                        "subject_id": SUBJECT,
                        "name": "合成复验设备",
                    })
                self.assertTrue(issued.get("ok"), issued)
                self.assertTrue(issued.get("credential"), "签发结果里有一次性凭据")
                self.assertEqual(issued.get("subject_id"), SUBJECT)
            finally:
                await plugin.terminate()
        asyncio.run(run())

    def test_life_prompt_carries_the_roles_own_persona(self):
        """日程规划用**角色自己的人设**，不是宿主默认人设（上一轮静默吃掉了）。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": True, "legacy_platform_id": SCOPE})
            await plugin.initialize()
            plugin._companion._app = None
            app, role = await self.boot_real_kernel(plugin, SCOPE)
            try:
                await app.roles.update(SCOPE, role.character_id,
                                       {"persona_text": PERSONA_MARKER}, role.revision)
                # 面板把角色设成默认角色（宿主设置里的映射随之更新）
                with plugin._bind_runtime(plugin._manager.resolve(SCOPE)):
                    marked = await plugin.companion_set_default_character(SCOPE, role.character_id)
                self.assertTrue(marked.get("ok"), marked)
                runtime = plugin._manager.resolve(SCOPE)
                runtime.settings.life["provider_id"] = "synthetic-audit-provider"
                prompts: list[str] = []

                async def text_chat(**kwargs):
                    prompts.append(str(kwargs.get("prompt") or ""))
                    return SimpleNamespace(completion_text="{}")

                plugin.context = SimpleNamespace(
                    get_provider_by_id=lambda _: SimpleNamespace(text_chat=text_chat))
                with plugin._bind_runtime(runtime):
                    await plugin._life_generate("合成日程规划输入", runtime)
                self.assertTrue(prompts, "合成 provider 收到了 prompt")
                self.assertIn(PERSONA_MARKER, prompts[0], "prompt 里带的是角色自己的公开人设")
            finally:
                await plugin.terminate()
        asyncio.run(run())

    # -- P1-2：默认单实例的实例身份 ------------------------------------------

    def test_default_single_instance_shares_one_scope_key(self):
        """默认单实例（隔离关闭）：面板、QQ、角色、设备用**同一把**钥匙。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": False})
            await plugin.initialize()
            plugin._companion._app = None
            runtime = plugin._manager.legacy_runtime
            scope = runtime.scope
            self.assertEqual(scope, LEGACY_SCOPE, "隔离关闭时面板用的是 legacy 桶")
            app, role = await self.boot_real_kernel(plugin, scope)
            try:
                # QQ 事件解析到的 scope 必须与面板同一把（**不是**平台实例 ID）
                event = _QQEvent(message_id="audit-default-scope")
                wiring = plugin._companion
                resolved = await wiring.resolve_event_scope(event)
                self.assertEqual(resolved, scope, "QQ 事件落到面板那把钥匙上")
                self.assertNotEqual(resolved, event.get_platform_id(),
                                    "单实例下不再拿平台实例 ID 当另一把钥匙")

                # 面板写默认角色（同一个 scope 键）→ QQ 真的接管
                with plugin._bind_runtime(runtime):
                    result = await plugin.companion_set_default_character(scope, role.character_id)
                self.assertTrue(result.get("ok"), result)
                await app.configure({**kernel_config_of(plugin._host_settings.companion),
                                     "default_characters": {scope: role.character_id}})

                replies = []
                with plugin._bind_runtime(runtime):
                    replies = [item async for item in wiring.relay_event(event)]
                self.assertEqual(len(replies), 1, "QQ 真的接管了这个实例")
                self.assertEqual(app._runner.model_calls, 1, "模型被调用了一次")
            finally:
                await plugin.terminate()
        asyncio.run(run())

    def test_isolated_instances_keep_their_own_scope_key(self):
        """隔离开启：每个平台实例仍是自己的钥匙（多实例隔离不被破坏）。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": True, "legacy_platform_id": SCOPE})
            await plugin.initialize()
            try:
                wiring = plugin._companion
                event = _QQEvent(message_id="audit-isolated-scope")
                resolved = await wiring.resolve_event_scope(event)
                self.assertEqual(resolved, event.get_platform_id(),
                                 "隔离开启时 scope 就是平台实例 ID")
                runtime = plugin._manager.resolve(resolved)
                self.assertEqual(runtime.scope, resolved, "面板与 QQ 用同一把钥匙")
            finally:
                await plugin.terminate()
        asyncio.run(run())

    def test_default_character_can_be_set_from_the_panel(self):
        """面板能设默认角色（用户不用手写映射键），并且只对本实例生效。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": True, "legacy_platform_id": SCOPE})
            await plugin.initialize()
            plugin._companion._app = None
            app, role = await self.boot_real_kernel(plugin, SCOPE)
            try:
                runtime = plugin._manager.resolve(SCOPE)
                with plugin._bind_runtime(runtime):
                    result = await plugin.companion_set_default_character(SCOPE, role.character_id)
                self.assertTrue(result.get("ok"), result)
                self.assertEqual(result.get("default_character_id"), role.character_id)
                self.assertEqual(plugin.companion_default_character(SCOPE), role.character_id)
                # 映射键就是实例 scope（不是机器人账号、也不是猜出来的键）
                mapping = plugin._host_settings.companion["default_characters"]
                self.assertEqual(list(mapping), [SCOPE])
            finally:
                await plugin.terminate()
        asyncio.run(run())

    # -- P2-4：亲密对象名单是权威来源 ----------------------------------------

    def test_intimate_list_drives_pairing_and_does_not_grant_chat(self):
        """亲密名单＝最亲密名单（love_peers）：驱动配对；**不推导**聊天许可。"""
        async def run():
            plugin = self.plugin(bot_isolation={"enable": True, "legacy_platform_id": SCOPE})
            await plugin.initialize()
            plugin._companion._app = None
            app, role = await self.boot_real_kernel(plugin, SCOPE)
            try:
                runtime = plugin._manager.resolve(SCOPE)
                # 面板保存亲密名单 → 权威来源（设置里的 love_peers）真的变了
                with plugin._bind_runtime(runtime):
                    saved = await plugin.companion_set_intimate_subjects(SCOPE, [SUBJECT_OTHER])
                self.assertTrue(saved.get("ok"), saved)
                runtime = plugin._manager.resolve(SCOPE)
                self.assertEqual(list(runtime.settings.love_peers), [SUBJECT_OTHER],
                                 "权威名单＝设置里的最亲密名单")
                self.assertEqual(plugin.companion_intimate_subjects(SCOPE), [SUBJECT_OTHER])
                # 内核里那份只是镜像
                mirror = await app.access.snapshot(SCOPE)
                self.assertEqual(mirror["intimate"], [SUBJECT_OTHER])

                # 聊天许可名单收紧：亲密但不在许可名单里的主体不许配对
                await app.access.set_chat_roster(SCOPE, [SUBJECT], configured=True)
                with plugin._bind_runtime(runtime):
                    state = await plugin.companion_devices()
                self.assertNotIn(SUBJECT_OTHER, state["subjects"],
                                 "亲密不等于可以聊天：不在许可名单里的主体不出现在可选项")
                with plugin._bind_runtime(runtime):
                    refused = await plugin.companion_device_issue({
                        "character_id": role.character_id,
                        "subject_id": SUBJECT_OTHER,
                        "name": "越权设备",
                    })
                self.assertFalse(refused.get("ok"), refused)
                self.assertIn("聊天许可", str(refused.get("error") or ""))

                # 许可名单放开后，同一份亲密名单立刻能配对
                await app.access.set_chat_roster(SCOPE, [SUBJECT, SUBJECT_OTHER], configured=True)
                with plugin._bind_runtime(runtime):
                    state = await plugin.companion_devices()
                self.assertIn(SUBJECT_OTHER, state["subjects"])
                with plugin._bind_runtime(runtime):
                    issued = await plugin.companion_device_issue({
                        "character_id": role.character_id,
                        "subject_id": SUBJECT_OTHER,
                        "name": "获准设备",
                    })
                self.assertTrue(issued.get("ok"), issued)
            finally:
                await plugin.terminate()
        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
