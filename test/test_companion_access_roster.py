"""名单接线：聊天许可名单与亲密对象名单（验收接线缺口 2）。

原缺口：生产代码**没有任何入口**能写这两份名单（``set_chat_roster`` /
``set_intimate_subjects`` 无人调用），而"空名单＝永远放行"让"已配置为空"
与"未配置"混成一件事——主人想"谁都不许聊"根本表达不出来。

这里钉住：
1. **未配置 ≠ 已配置为空**：未配置放行；已配置为空＝谁都不许聊；
2. QQ 与设备走**同一个**服务端判定（设备凭据不替名单外主体拿聊天权）；
3. Dashboard 有真入口：GET 读、POST 写，写完立刻对 QQ/设备判定生效；
4. 旧名单文件（没有 configured 标记）语义不变：空＝未配置，非空＝已配置。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DIARY_WEB_OFFLINE", "1")
"""离线桩形状（``{"_stub": ...}``）——真机上装了 astrbot 也不代表有活着的 Dashboard。"""

PLUGIN_DIR = Path(__file__).resolve().parents[1]
for _path in (PLUGIN_DIR, PLUGIN_DIR / "test"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from core.companion.actors_policy import (  # noqa: E402
    MODE_ALLOW_LIST,
    MODE_UNCONFIGURED,
    AccessPolicy,
)

SCOPE = "qq_bot"
SUBJECT_OK = "10001"
SUBJECT_OTHER = "10002"


class AccessPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory(prefix="denia-roster-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    async def test_unconfigured_allows_everybody(self) -> None:
        policy = AccessPolicy(self.base)
        self.assertTrue(await policy.allows_chat(SCOPE, SUBJECT_OK))
        self.assertTrue(await policy.allows_chat(SCOPE, SUBJECT_OTHER))
        snapshot = await policy.snapshot(SCOPE)
        self.assertEqual(snapshot["chat_roster_mode"], MODE_UNCONFIGURED)
        self.assertFalse(snapshot["chat_roster_configured"])

    async def test_configured_allow_list_is_hard_constraint(self) -> None:
        policy = AccessPolicy(self.base)
        await policy.set_chat_roster(SCOPE, [SUBJECT_OK], configured=True)
        self.assertTrue(await policy.allows_chat(SCOPE, SUBJECT_OK))
        self.assertFalse(await policy.allows_chat(SCOPE, SUBJECT_OTHER))
        snapshot = await policy.snapshot(SCOPE)
        self.assertEqual(snapshot["chat_roster_mode"], MODE_ALLOW_LIST)
        self.assertTrue(snapshot["chat_roster_configured"])

    async def test_configured_empty_denies_everybody(self) -> None:
        """**已配置为空 = 谁都不许聊**——与"未配置"必须分得开。"""
        policy = AccessPolicy(self.base)
        await policy.set_chat_roster(SCOPE, [], configured=True)
        self.assertFalse(await policy.allows_chat(SCOPE, SUBJECT_OK))
        self.assertFalse(await policy.allows_chat(SCOPE, SUBJECT_OTHER))
        snapshot = await policy.snapshot(SCOPE)
        self.assertEqual(snapshot["chat_roster_mode"], MODE_ALLOW_LIST)
        self.assertEqual(snapshot["chat_roster"], [])

    async def test_clear_returns_to_unconfigured(self) -> None:
        policy = AccessPolicy(self.base)
        await policy.set_chat_roster(SCOPE, [SUBJECT_OK], configured=True)
        await policy.clear_chat_roster(SCOPE)
        self.assertTrue(await policy.allows_chat(SCOPE, SUBJECT_OTHER))
        snapshot = await policy.snapshot(SCOPE)
        self.assertEqual(snapshot["chat_roster_mode"], MODE_UNCONFIGURED)

    async def test_persisted_across_policy_instances(self) -> None:
        policy = AccessPolicy(self.base)
        await policy.set_chat_roster(SCOPE, [], configured=True)
        again = AccessPolicy(self.base)
        self.assertFalse(await again.allows_chat(SCOPE, SUBJECT_OK))
        self.assertEqual((await again.snapshot(SCOPE))["chat_roster_mode"], MODE_ALLOW_LIST)

    async def test_legacy_file_without_configured_flag(self) -> None:
        """旧名单文件语义不变：空名单＝未配置（放行），非空＝已配置。"""
        path = self.base / SCOPE / "access.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"schema_version": 1, "chat_roster": [], "intimate": []}),
            encoding="utf-8",
        )
        policy = AccessPolicy(self.base)
        self.assertTrue(await policy.allows_chat(SCOPE, SUBJECT_OTHER))
        path.write_text(
            json.dumps({"schema_version": 1, "chat_roster": [SUBJECT_OK], "intimate": []}),
            encoding="utf-8",
        )
        legacy = AccessPolicy(self.base)
        self.assertTrue(await legacy.allows_chat(SCOPE, SUBJECT_OK))
        self.assertFalse(await legacy.allows_chat(SCOPE, SUBJECT_OTHER))

    async def test_qq_and_device_share_one_decision(self) -> None:
        """同一个判定：名单外的主体，QQ 与设备都拿不到 Actor。"""
        from adapters.companion.bootstrap import create_application
        from core.companion import errors

        app = await create_application(
            context=None,
            data_root=self.base / "data",
            config={"enabled": True, "provider_id": "", "default_characters": {},
                    "max_tool_steps": 2, "turn_timeout_seconds": 5},
        )
        try:
            role = await app.roles.create(SCOPE, {"display_name": "达妮娅", "persona_text": "人设"})
            await app.access.set_chat_roster(SCOPE, [SUBJECT_OK], configured=True)
            for channel in ("qq", "device"):
                with self.assertRaises(errors.CompanionError) as caught:
                    await app.actors.for_subject(
                        SCOPE, role.character_id, SUBJECT_OTHER, channel=channel
                    )
                self.assertEqual(caught.exception.code, "forbidden", channel)
                actor = await app.actors.for_subject(
                    SCOPE, role.character_id, SUBJECT_OK, channel=channel
                )
                self.assertEqual(actor.subject_id, SUBJECT_OK)
        finally:
            await app.close()


class AccessHandlerTests(unittest.IsolatedAsyncioTestCase):
    """Dashboard 入口：GET 读、POST 写（写完立刻对判定生效）。"""

    async def asyncSetUp(self) -> None:
        import tempfile

        from adapters.companion.bootstrap import create_application

        self._tmp = tempfile.TemporaryDirectory(prefix="denia-roster-api-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.app = await create_application(
            context=None,
            data_root=self.base / "data",
            config={"enabled": True, "provider_id": "", "default_characters": {},
                    "max_tool_steps": 2, "turn_timeout_seconds": 5},
        )
        self.addCleanup(self.app.close)
        self.role = await self.app.roles.create(SCOPE, {"display_name": "达妮娅", "persona_text": "人设"})

        from web_api import handlers

        self.handlers = handlers
        wiring = SimpleNamespace(app=self.app, active=True, reason="",
                                 status=lambda: {"state": "ready"})
        # 亲密对象名单的**权威来源**在插件侧（设置里的最亲密名单）；
        # 这里用一个替身模拟它，内核里的 access.intimate 只是镜像。
        self.authoritative_intimate: list[str] = []

        async def set_intimate(scope_id, subject_ids):
            self.authoritative_intimate = [str(item) for item in subject_ids]
            await self.app.access.set_intimate_subjects(scope_id, self.authoritative_intimate)
            return {"ok": True}

        self.deps = SimpleNamespace(
            _companion=wiring,
            _require_runtime=lambda: SimpleNamespace(scope=SCOPE),
            companion_intimate_subjects=lambda scope: list(self.authoritative_intimate),
            companion_set_intimate_subjects=set_intimate,
        )

    def call(self, name: str, *, body=None):
        fake = SimpleNamespace(
            query={}, username="admin", content_length=None,
            json=lambda default=None: _async_value(body if body is not None else default),
            files=None,
        )
        original = self.handlers.request
        self.handlers.request = fake
        try:
            handler = self.handlers.build_handlers(self.deps)[name]
            return asyncio.run(self.handlers.logged_handler(name, handler)())
        finally:
            self.handlers.request = original

    def data_of(self, response):
        self.assertEqual(response["_stub"], "json_response")
        self.assertEqual(response["status"], 200)
        return response["data"]

    def error_of(self, response):
        self.assertEqual(response["_stub"], "error_response")
        self.assertEqual(response["status"], 400)
        return response["message"]

    async def _allows(self, subject_id: str) -> bool:
        return await self.app.access.allows_chat(SCOPE, subject_id)

    def test_get_returns_unconfigured_by_default(self) -> None:
        data = self.data_of(self.call("companion_access"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["scope_id"], SCOPE)
        self.assertEqual(data["chat_roster_mode"], MODE_UNCONFIGURED)
        self.assertEqual(data["chat_roster"], [])
        self.assertEqual(data["intimate"], [])

    def test_save_allow_list_takes_effect_for_qq_and_device(self) -> None:
        data = self.data_of(self.call("companion_access_save", body={
            "chat_roster_mode": MODE_ALLOW_LIST,
            "chat_roster": [SUBJECT_OK],
            "intimate": [SUBJECT_OK],
        }))
        self.assertTrue(data["ok"])
        self.assertEqual(data["chat_roster_mode"], MODE_ALLOW_LIST)
        self.assertEqual(data["chat_roster"], [SUBJECT_OK])
        self.assertEqual(data["intimate"], [SUBJECT_OK])
        # 亲密对象名单读的是**权威来源**，内核里那份只是镜像
        self.assertEqual(data["intimate_source"], "love_peers")
        self.assertEqual(self.authoritative_intimate, [SUBJECT_OK])
        # 判定立刻生效（同一个服务端判定）
        self.assertTrue(asyncio.run(self._allows(SUBJECT_OK)))
        self.assertFalse(asyncio.run(self._allows(SUBJECT_OTHER)))

    def test_save_configured_empty_denies_everybody(self) -> None:
        data = self.data_of(self.call("companion_access_save", body={
            "chat_roster_mode": MODE_ALLOW_LIST,
            "chat_roster": [],
            "intimate": [],
        }))
        self.assertEqual(data["chat_roster_mode"], MODE_ALLOW_LIST)
        self.assertFalse(asyncio.run(self._allows(SUBJECT_OK)))

    def test_save_unconfigured_restores_open_access(self) -> None:
        self.call("companion_access_save", body={
            "chat_roster_mode": MODE_ALLOW_LIST, "chat_roster": [SUBJECT_OK], "intimate": [],
        })
        self.assertFalse(asyncio.run(self._allows(SUBJECT_OTHER)))
        data = self.data_of(self.call("companion_access_save", body={
            "chat_roster_mode": MODE_UNCONFIGURED, "chat_roster": [], "intimate": [],
        }))
        self.assertEqual(data["chat_roster_mode"], MODE_UNCONFIGURED)
        self.assertTrue(asyncio.run(self._allows(SUBJECT_OTHER)))

    def test_bad_mode_and_bad_list_are_400(self) -> None:
        self.error_of(self.call("companion_access_save", body={
            "chat_roster_mode": "whatever", "chat_roster": [], "intimate": [],
        }))
        self.error_of(self.call("companion_access_save", body={
            "chat_roster_mode": MODE_ALLOW_LIST, "chat_roster": "10001", "intimate": [],
        }))
        self.error_of(self.call("companion_access_save", body={
            "chat_roster_mode": MODE_ALLOW_LIST, "chat_roster": [1, 2], "intimate": [],
        }))


async def _async_value(value):
    return value


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
