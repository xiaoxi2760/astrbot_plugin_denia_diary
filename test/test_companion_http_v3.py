"""真正的 loopback HTTP：v3 设备协议（contracts/companion-v3）端到端。

用测试内生成的临时凭据打真监听器（aiohttp + 127.0.0.1:0），内核用
FakeCompanionApplication（遵守契约工厂）。覆盖：配对、capabilities、chat 的
200/202/409、turns 查回、幂等与冲突、state、鉴权/撤销/字段白名单/大小边界，
以及内核未就绪时聊天以 503 明确拒绝。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from support_companion_app import FakeCompanionApplication


class _FakeKernelHost:
    """最小插件替身：只提供 v3 回调需要的接线（不需要完整 DeniaDiary）。

    真插件的回调链路在 test_companion_integration_sources 与 test_pet_bridge_integration
    覆盖；这里聚焦协议本身——同一套回调代码由 integration.CompanionWiring 提供，
    所以用它的真实实现 + 真实 V3DeviceStore，只把内核换成 Fake。
    """

    context = None  # 内核工厂收到的宿主 Context（离线测试为 None）

    def __init__(self, root: Path) -> None:
        import sys
        import types

        from core.pet_state.v3_devices import V3DeviceStore
        # integration.companion 的相对导入在顶层上下文用 core/pet_bridge 分支，
        # 需要 CompanionWiring 接受的最小面：_host_settings / _manager / _bind_runtime / _now。
        sys.modules.setdefault("plugin_under_test", types.ModuleType("plugin_under_test"))
        from integration.companion import CompanionWiring

        self._root = root
        self._devices = V3DeviceStore(root / "companion" / "devices" / "companion-devices.json")
        self.enabled = True
        self.pet_bridge = {"enabled": True, "host": "127.0.0.1", "port": 0, "agent_id": "yaya"}
        self.companion = {
            "enabled": True, "provider_id": "",
            "default_characters": {"legacy": "char_x"},
            "max_tool_steps": 8, "turn_timeout_seconds": 90,
        }
        self._fake = FakeCompanionApplication()
        self._wiring = CompanionWiring(self, self._devices)

    # --- CompanionWiring 需要的插件面 -----------------------------------------
    @property
    def _host_settings(self):
        return self

    @property
    def _manager(self):
        return self

    @property
    def isolation_on(self):
        return False

    @property
    def legacy_runtime(self):
        return self

    @property
    def scope(self):
        return "legacy"

    @property
    def settings(self):
        return self

    @property
    def love_peers(self):
        return ("10001",)

    def zone(self):
        from datetime import timezone as tz

        return tz.utc

    @property
    def life(self):
        return _DeadLife()

    @property
    def state(self):
        return _DeadState()

    def resolve(self, scope_id):
        return self if scope_id == "legacy" else None

    def companion_data_root(self):
        return self._root / "companion"

    def _scope_denied_reason(self, session):
        return ""  # 测试宿主不启用范围限制

    async def prepare_session_turn(self, session, *, query_text: str = ""):
        return {"session": session, "message": str(query_text or ""), "comment": ""}

    def render_session_context(self, prepared):
        if not prepared:
            return ""
        return f"（获准上下文：{prepared.get('message') or ''}）"

    def _bind_runtime(self, runtime):
        import contextlib

        return contextlib.nullcontext()

    def _now(self):
        return datetime.now(timezone.utc)

    # --- 内核生命周期 ----------------------------------------------------------
    async def boot(self):
        # 顶层上下文：把契约工厂的解析点指到 Fake（真实内核启动由
        # test_companion_integration_sources.RealKernelSmokeTests 覆盖）
        import sys
        import types

        app = self._fake
        holder = self

        async def create_application(*, context, data_root, config, context_source=None, tool_source=None, grant_checker=None, scope_resolver=None):
            app.context_source = context_source
            app.tool_source = tool_source
            app.data_root = str(data_root)
            await app.configure(config or {})
            return app

        module = types.ModuleType("adapters.companion.bootstrap")
        module.create_application = create_application
        sys.modules["adapters.companion.bootstrap"] = module
        await self._wiring.start()
        assert self._wiring.state == "ready", self._wiring.reason
        return holder._wiring

    def issue(self, name="测试设备", subject="10001", scope="legacy", character="char_x"):
        return self._devices.issue(
            name=name,
            binding={"scope_id": scope, "character_id": character, "subject_id": subject},
            permissions=["chat:write", "turn:read", "state:read"],
            now=datetime.now(timezone.utc),
        )

    async def close(self):
        await self._wiring.close()


class _DeadLife:
    def snapshot(self, now=None):
        return {"ok": True, "enabled": False, "date": now.date().isoformat(),
                "timezone": "UTC", "revision": 0, "activities": []}


class _DeadState:
    def public_mood(self, now=None):
        return {"status": "empty", "word": None, "observed_at": None, "valid_until": None}


class V3CompanionHTTPAcceptance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="denia-v3-http-")
        self.root = Path(self._tmp.name)
        self.host = _FakeKernelHost(self.root)
        wiring = await self.host.boot()
        from pet_bridge.server import PetStateServer

        self.server = PetStateServer(v3_callbacks={
            "authenticate": wiring.v3_authenticate,
            "capabilities": wiring.v3_capabilities,
            "chat": wiring.v3_chat,
            "query": wiring.v3_query,
            "cancel": wiring.v3_cancel,
            "state": wiring.v3_state,
        })
        listener = await self.server.start("127.0.0.1", 0)
        self.assertTrue(listener["running"], listener)
        self.base = f"http://127.0.0.1:{listener['port']}/api/pet/v3"
        # 先在 Fake 内核里建出绑定引用的那个角色（服务端校验角色存在且启用）
        role = await self.host._wiring.app.roles.create(
            "legacy", {"display_name": "达妮娅", "persona_text": "测试人设"})
        self.character_id = role["character_id"]
        self.issued = self.host.issue(character=self.character_id)
        self.headers = {"Authorization": "Bearer " + self.issued["credential"]}
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.session.close()
        await self.server.stop()
        await self.host.close()
        self._tmp.cleanup()

    async def get(self, path, **kwargs):
        async with self.session.get(self.base + path, **kwargs) as response:
            return response.status, await response.json(), response.headers

    async def post(self, path, body=None, **kwargs):
        async with self.session.post(self.base + path, **kwargs) as response:
            text = await response.text()
            return response.status, (json.loads(text) if text else {}), response.headers

    async def delete(self, path, **kwargs):
        async with self.session.delete(self.base + path, **kwargs) as response:
            text = await response.text()
            return response.status, (json.loads(text) if text else {}), response.headers

    # ---- 配对与鉴权 -----------------------------------------------------------

    async def test_valid_credential_lists_identity_without_self_report(self):
        status, payload, _ = await self.get("/capabilities", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(payload["protocol_version"], 3)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["character_id"], self.character_id)
        self.assertEqual(payload["scope_id"], "legacy")
        caps = payload["capabilities"]
        self.assertTrue(caps["chat"])
        self.assertTrue(caps["turn_query"])
        self.assertTrue(caps["state"])       # state 由 B 实装（真实投影）
        self.assertFalse(caps["voice"])      # 未验收能力恒为 false
        self.assertFalse(caps["streaming"])
        self.assertFalse(caps["media"])

    async def test_missing_or_bad_credential_is_401_and_query_token_rejected(self):
        status, payload, _ = await self.get("/capabilities")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")
        status, _, _ = await self.get("/capabilities?token=leak", headers=self.headers)
        self.assertEqual(status, 401)
        status, payload, _ = await self.get("/capabilities", headers={"Authorization": "Bearer denia3.bogus"})
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")

    async def test_revoked_credential_is_403_immediately(self):
        status, _, _ = await self.get("/capabilities", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertTrue(self.host._devices.revoke(self.issued["device_id"]))
        status, payload, _ = await self.get("/capabilities", headers=self.headers)
        # 撤销后凭据不再可解析：按 401 处理（README：401/403 客户端同样清凭据停重试）
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")

    async def test_device_credential_cannot_reach_admin_api(self):
        # 管理面只存在于 Dashboard 路由（web_api），监听器上根本没有那些路径
        for path in ("/companion/roles", "/pet/v3-devices", "/settings"):
            status, _, _ = await self.get(path, headers=self.headers)
            self.assertEqual(status, 404, path)

    # ---- chat 与 turns --------------------------------------------------------

    async def test_chat_completed_roundtrip_and_turns_query(self):
        request_id = "request_" + "a" * 8
        status, payload, _ = await self.post(
            "/chat", json={"request_id": request_id, "text": "今晚想听你说话"},
            headers=self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(payload["protocol_version"], 3)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["validated_reply"], "（测试回复）")
        self.assertTrue(payload["turn_id"])
        self.assertTrue(payload["conversation_id"])
        # turns 查回同一回合
        status, again, _ = await self.get(f"/turns/{request_id}", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(again["turn_id"], payload["turn_id"])
        self.assertEqual(again["validated_reply"], "（测试回复）")
        # 未知 request_id → 404
        status, payload, _ = await self.get("/turns/request_unknown_0001", headers=self.headers)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error_code"], "not_found")

    async def test_chat_idempotent_same_text_conflict_on_different_text(self):
        request_id = "request_" + "b" * 8
        first = await self.post("/chat", json={"request_id": request_id, "text": "早安"},
                                headers=self.headers)
        self.assertEqual(first[0], 200)
        second = await self.post("/chat", json={"request_id": request_id, "text": "早安"},
                                 headers=self.headers)
        self.assertEqual(second[0], 200)
        self.assertEqual(second[1]["turn_id"], first[1]["turn_id"])
        conflict = await self.post("/chat", json={"request_id": request_id, "text": "晚安"},
                                   headers=self.headers)
        self.assertEqual(conflict[0], 409)
        self.assertEqual(conflict[1]["error_code"], "conflict")

    async def test_chat_pending_and_uncertain_statuses(self):
        app = self.host._wiring.app
        request_id = "request_" + "c" * 8
        app.script(request_id, "pending")
        status, payload, _ = await self.post("/chat", json={"request_id": request_id, "text": "在吗"},
                                             headers=self.headers)
        self.assertEqual(status, 202)
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["validated_reply"], "")
        app.script(request_id, "uncertain")
        record = next(iter(app._turns.values()))
        record.update(status="uncertain", error_code="uncertain")
        status, payload, _ = await self.get(f"/turns/{request_id}", headers=self.headers)
        self.assertEqual(status, 409)
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["status"], "uncertain")

    async def test_chat_failed_status_maps_to_409(self):
        app = self.host._wiring.app
        request_id = "request_" + "d" * 8
        app.script(request_id, "failed")
        status, payload, _ = await self.post("/chat", json={"request_id": request_id, "text": "在吗"},
                                             headers=self.headers)
        self.assertEqual(status, 409)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["ok"], False)

    async def test_kernel_unavailable_is_503_not_a_fake_answer(self):
        self.host._wiring._app = None
        self.host._wiring.state = "unavailable"
        status, payload, _ = await self.post(
            "/chat", json={"request_id": "request_offline1", "text": "在吗"},
            headers=self.headers)
        self.assertEqual(status, 503)
        self.assertEqual(payload["error_code"], "unavailable")

    # ---- 撤销回合（DELETE /turns/{request_id}）------------------------------

    async def test_cancel_turn_route(self):
        request_id = "request_" + "e" * 8
        status, payload, _ = await self.post(
            "/chat", json={"request_id": request_id, "text": "在吗"}, headers=self.headers)
        self.assertEqual(status, 200)
        turn_id = payload["turn_id"]
        # 撤销：已完成回合不可撤销，但幂等回同一回合
        status, cancelled, _ = await self.delete(f"/turns/{request_id}", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["ok"], True)
        self.assertEqual(cancelled["request_id"], request_id)
        self.assertEqual(cancelled["turn_id"], turn_id)
        self.assertEqual(cancelled["status"], "completed")

    async def test_cancel_unknown_turn_is_404(self):
        status, payload, _ = await self.delete(
            "/turns/request_unknown_002", headers=self.headers)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error_code"], "not_found")

    async def test_cancel_requires_credential(self):
        status, payload, _ = await self.delete("/turns/request_any_0001")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")
        # 撤销后的凭据同样不再能撤销
        self.assertTrue(self.host._devices.revoke(self.issued["device_id"]))
        status, payload, _ = await self.delete(
            "/turns/request_any_0001", headers=self.headers)
        self.assertEqual(status, 401)

    # ---- 字段白名单与边界 ------------------------------------------------------

    async def test_request_body_whitelist_and_limits(self):
        headers = self.headers
        cases = [
            ({}, 400),                                    # 缺字段
            ({"request_id": "request_x1", "text": "hi", "extra": 1}, 400),  # 白名单外字段
            ({"request_id": "short", "text": "hi"}, 400),  # request_id 太短
            ({"request_id": "request_x2", "text": ""}, 400),
            ({"request_id": "request_x3", "text": "x" * 4001}, 400),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                status, payload, _ = await self.post("/chat", json=body, headers=headers)
                self.assertEqual(status, expected)
                self.assertEqual(payload.get("error_code"), "invalid_request")
        status, payload, _ = await self.post(
            "/chat", json={"request_id": "request_x9", "text": "y" * 20000}, headers=headers)
        self.assertEqual(status, 413)
        self.assertEqual(payload["error_code"], "request_too_large")

    async def test_state_projection_and_subject_boundary(self):
        status, payload, _ = await self.get("/state", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertEqual(payload["protocol_version"], 3)
        self.assertEqual(payload["schema_version"], 3)
        self.assertIn("life", payload)
        self.assertIn("mood", payload)
        self.assertNotIn("principal_id", payload)
        # 未获准主体签发的凭据：绑定失效，403
        stranger = self.host.issue(name="冒认", subject="99999")
        status, payload, _ = await self.get(
            "/capabilities", headers={"Authorization": "Bearer " + stranger["credential"]})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
