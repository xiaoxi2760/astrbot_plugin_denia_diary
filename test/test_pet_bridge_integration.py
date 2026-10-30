"""主适配层的设备权限、独立情绪时效与监听生命周期验收。"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_main import PluginCase
from support import NOW, private_session


class PetBridgeIntegration(PluginCase):
    def plugin(self, **extra):
        return self.make_plugin({"love_peers": ["10001"], "life": {"enabled": False},
                                 "pet_bridge": {"enabled": True}, **extra})

    def devices(self, plugin):
        return asyncio.run(plugin.companion_devices())

    def issue(self, plugin):
        """直接向 v3 台账签发一条绑定（管理入口需要内核就绪，单测绕过它验证台账本身）。"""
        from datetime import datetime, timezone as _tz
        result = plugin._companion_devices.issue(
            name="我的电脑",
            binding={"scope_id": plugin._manager.legacy_runtime.scope,
                     "character_id": "char_synthetic", "subject_id": "10001"},
            permissions=["chat:write", "turn:read", "state:read"],
            now=datetime.now(_tz.utc),
        )
        self.assertTrue(result["ok"], result)
        return result

    def test_v3_issue_requires_ready_kernel_and_admin_path_is_gated(self):
        plugin = self.plugin()
        result = asyncio.run(plugin.companion_device_issue(
            {"name": "我的电脑", "character_id": "char_x", "subject_id": "10001"}))
        self.assertFalse(result["ok"])
        self.assertIn("陪伴内核未就绪", result["error"])
        self.assertEqual(self.devices(plugin)["devices"], [])

    def test_issue_authenticate_revoke_and_no_list_secret(self):
        plugin = self.plugin()
        issued = self.issue(plugin)
        binding = asyncio.run(plugin._companion.v3_authenticate(issued["credential"]))
        self.assertEqual(binding["subject_id"], "10001")
        self.assertEqual(binding["character_id"], "char_synthetic")
        listing = json.dumps(self.devices(plugin), ensure_ascii=False)
        self.assertNotIn(issued["credential"], listing)
        self.assertNotIn("token_hash", listing)
        result = asyncio.run(plugin.companion_device_revoke({"device_id": issued["device_id"]}))
        self.assertTrue(result["ok"])
        self.assertIsNone(asyncio.run(plugin._companion.v3_authenticate(issued["credential"])))

    def test_unauthorized_subject_or_tampered_binding_is_rejected(self):
        plugin = self.plugin()
        issued = self.issue(plugin)
        binding = asyncio.run(plugin._companion.v3_authenticate(issued["credential"]))
        # 主体被移出该实例获准名单：绑定失效
        plugin.settings = self.module.settings_mod.load_settings(
            {"love_peers": [], "pet_bridge": {"enabled": True}})
        self.assertFalse(asyncio.run(plugin._companion._binding_active(binding)))
        with self.assertRaises(PermissionError):
            asyncio.run(plugin._companion.v3_authenticate(issued["credential"]))
        # 手改绑定的身份字段：与台账不一致，按失效处理（fail closed）
        plugin.settings = self.module.settings_mod.load_settings(
            {"love_peers": ["10001"], "pet_bridge": {"enabled": True}})
        for key, value in (("subject_id", "someone-else"), ("scope_id", "official"), ("character_id", "char_other")):
            with self.subTest(key=key):
                tampered = dict(binding, **{key: value})
                self.assertFalse(asyncio.run(plugin._companion._binding_active(tampered)))

    def test_disabled_listener_does_not_import_or_open_network(self):
        plugin = self.plugin(pet_bridge={"enabled": False})
        with patch.object(plugin._pet_server, "start", side_effect=AssertionError("不应监听")):
            asyncio.run(plugin._setup_pet_bridge())
        self.assertFalse(self.devices(plugin)["listener"]["running"])

    def test_listener_start_failure_is_visible_without_breaking_plugin(self):
        plugin = self.plugin()
        async def fail(*args):
            raise OSError("含内部路径的错误不可直接展示")
        with patch.object(plugin._pet_server, "start", side_effect=fail):
            asyncio.run(plugin._setup_pet_bridge())
        status = self.devices(plugin)["listener"]
        self.assertFalse(status["running"])
        self.assertTrue(status["error"])
        self.assertNotIn("内部路径", status["error"])

    def test_corrupt_device_file_keeps_plugin_available_and_data_intact(self):
        plugin = self.plugin()
        path = plugin._companion_devices.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\xffbad')
        self.assertFalse(self.devices(plugin)["ok"])
        result = asyncio.run(plugin.companion_device_issue(
            {"name": "电脑", "character_id": "char_x", "subject_id": "10001"}))
        self.assertFalse(result["ok"])
        self.assertEqual(path.read_bytes(), b'\xffbad')

    def test_public_word_age_is_not_extended_by_coordinate_update(self):
        plugin = self.plugin()
        async def updates():
            await plugin.state.observe(private_session(), word="开心", now=NOW)
            await plugin.state.observe(private_session(), valence=0.9, now=NOW + timedelta(hours=5))
        asyncio.run(updates())
        view = plugin.state.public_mood(now=NOW + timedelta(hours=6, seconds=1))
        self.assertEqual(view["status"], "stale")
        self.assertIsNone(view["word"])
        self.assertEqual(view["observed_at"], NOW.isoformat())

    def test_word_only_update_keeps_its_own_timestamp(self):
        plugin = self.plugin()
        asyncio.run(plugin.state.observe(private_session(), word="安心", now=NOW))
        view = plugin.state.public_mood(now=NOW + timedelta(minutes=30))
        self.assertEqual(view["status"], "fresh")
        self.assertEqual(view["word"], "安心")
        self.assertEqual(view["valid_until"], (NOW + timedelta(hours=6)).isoformat())

    def test_legacy_word_age_survives_coordinate_update(self):
        plugin = self.plugin()
        old = NOW - timedelta(hours=7)
        asyncio.run(plugin.state.store.update_mood(lambda _: {"word": "旧心情", "updated_at": old.isoformat()}))
        asyncio.run(plugin.state.observe(private_session(), valence=1, now=NOW))
        view = plugin.state.public_mood(now=NOW)
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["observed_at"], old.isoformat())
        self.assertIsNone(view["word"])

    def test_failed_rebind_retains_old_listener_and_reports_actual_address(self):
        plugin = self.plugin()
        async def run():
            await plugin._pet_server.start("127.0.0.1", 0)
            old_server = plugin._pet_server
            old_port = old_server.status()["port"]
            self.assertEqual((await plugin.companion_devices())["listener"]["port"], old_port)
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen()
                port = occupied.getsockname()[1]
                plugin.settings = self.module.settings_mod.load_settings({"pet_bridge": {"enabled": True, "port": port}})
                await plugin._setup_pet_bridge()
                self.assertIs(plugin._pet_server, old_server)
                status = (await plugin.companion_devices())["listener"]
                self.assertTrue(status["running"])
                self.assertEqual(status["port"], old_port)
                self.assertEqual(status["configured_port"], port)
                self.assertTrue(status["error"])
            await plugin.terminate()
        asyncio.run(run())

    def test_future_word_is_not_displayed_as_fresh(self):
        plugin = self.plugin()
        asyncio.run(plugin.state.observe(private_session(), word="开心", now=NOW + timedelta(hours=1)))
        self.assertEqual(plugin.state.public_mood(now=NOW)["status"], "empty")

    def test_corrupt_state_is_unavailable_and_preserved(self):
        plugin = self.plugin()
        plugin.layout.state.write_bytes(b'\xffbroken')
        self.assertEqual(plugin.state.public_mood(now=NOW)["status"], "unavailable")
        self.assertEqual(plugin.layout.state.read_bytes(), b'\xffbroken')

    def test_v3_only_listener_and_terminate_release_port(self):
        import aiohttp
        plugin = self.plugin()
        issued = self.issue(plugin)
        async def run():
            await plugin._setup_pet_bridge()
            status = plugin._pet_server.status()
            self.assertTrue(status["running"], status)
            port = status["port"]
            headers = {"Authorization": "Bearer " + issued["credential"]}
            async with aiohttp.ClientSession() as client:
                # v3 路由已注册（capabilities 需要内核就绪，未就绪以 unavailable 明确拒绝）
                async with client.get(f"http://127.0.0.1:{port}/api/pet/v3/capabilities", headers=headers) as response:
                    self.assertEqual(response.status, 503)
                # 新主线不注册 v1/v2：旧端点一律 404，凭据也换不回旧协议
                async with client.get(f"http://127.0.0.1:{port}/api/pet/v1/snapshot", headers=headers) as response:
                    self.assertEqual(response.status, 404)
                async with client.post(f"http://127.0.0.1:{port}/api/pet/v2/chat", headers=headers, json={}) as response:
                    self.assertEqual(response.status, 404)
            await plugin.terminate()
            self.assertFalse(plugin._pet_server.status()["running"])
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
        asyncio.run(run())

    def test_invalid_listener_config_is_disabled(self):
        load = self.module.settings_mod.load_settings
        for config in [{"host": "http://bad"}, {"port": True}, {"port": 80}, {"agent_id": "../oops"}]:
            settings = load({"pet_bridge": {"enabled": True, **config}})
            self.assertFalse(settings.pet_bridge["enabled"])
            self.assertTrue(settings.warnings)
