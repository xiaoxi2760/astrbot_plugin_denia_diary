"""设备撤销与在途回合（验收 A+B1）。

原缺陷：设备撤销只挡**后续**认证；在途回合照样跑完模型、派发写工具
（diary_write / note_add…）、写历史、返回 completed —— 撤了也没用。

这里钉住：
- 回合与**设备绑定**关联（grant），内核在执行前、每次写工具派发前、
  提交前各复核一次；
- 撤销后：写工具不再派发、不写新历史、不返回可采纳的 completed；
- QQ 回合（无 grant）不受设备撤销影响——不误伤无关回合；
- 账本里只落**标识**（device_id 等），**不落任何凭据**。
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone

import support_companion_core  # noqa: F401  (sys.path 注入)
from core.companion import errors
from core.companion.bridge import AgentRunResult, ToolEvent
from support_companion_core import (
    PLATFORM_ID,
    CompanionCase,
    FakeContextSource,
    FakeToolSource,
    make_role,
)


class PausableRunner:
    """可暂停的 runner：模型先等放行，放行后才尝试派发写工具。"""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.started = asyncio.Event()
        self.model_calls = 0
        self.dispatched: list[str] = []

    async def run_turn(self, *, actor, turn_id, channel, system_prompt, prompt,
                       contexts, max_steps, observer, allow_tools=True):
        self.model_calls += 1
        self.started.set()
        await self.gate.wait()
        await observer.on_tool_event(
            turn_id,
            ToolEvent(call_id=f"{turn_id}-c1", name="diary_write", write=True),
            phase="dispatch",
        )
        self.dispatched.append("diary_write")
        await observer.on_tool_event(
            turn_id,
            ToolEvent(call_id=f"{turn_id}-c1", name="diary_write", write=True, outcome="done"),
            phase="result",
        )
        return AgentRunResult(text="（合成回复）写好了。", tool_events=[])


class DeviceGrantTests(CompanionCase):
    def _build(self, grant_checker):
        from adapters.companion.bootstrap import create_application

        tool_source = FakeToolSource()
        return create_application(
            context=None,
            data_root=self.root / "data",
            config={"enabled": True, "provider_id": "", "default_characters": {},
                    "max_tool_steps": 4, "turn_timeout_seconds": 5},
            context_source=FakeContextSource(),
            tool_source=tool_source,
            runner=PausableRunner(),
            grant_checker=grant_checker,
        )

    def test_revoked_device_stops_inflight_turn(self) -> None:
        """模型等待期间撤销设备 → 放行后写工具不派发、不写历史、不 completed。"""

        async def run():
            state = {"revoked": False}

            async def checker(actor, turn_id, grant):
                if state["revoked"]:
                    raise errors.forbidden("设备绑定已撤销，本回合终止")

            app = await self._build(checker)
            try:
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="device"
                )
                grant = {
                    "kind": "device",
                    "device_id": "dv3_" + "0" * 32,
                    "scope_id": PLATFORM_ID,
                    "character_id": role.character_id,
                    "subject_id": "10001",
                }
                task = asyncio.create_task(
                    app.chat.execute(actor, "req-revoke-1", "帮我写篇日记", grant=grant)
                )
                await asyncio.wait_for(app._runner.started.wait(), timeout=5)
                state["revoked"] = True       # 撤销发生在模型等待期间
                app._runner.gate.set()        # 放行工具循环
                result = await asyncio.wait_for(task, timeout=10)

                self.assertNotEqual(result.status, "completed")
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error_code, "forbidden")
                # 写工具没有被派发
                self.assertEqual(app._runner.dispatched, [])
                # 没有写入新历史
                history = await app._history.load(actor.conversation_id, 10)
                self.assertEqual(history, [])
            finally:
                await app.close()

        asyncio.run(run())

    def test_active_device_grant_lets_turn_finish(self) -> None:
        """没撤销时，写工具照常派发、回合正常完成。"""

        async def run():
            async def checker(actor, turn_id, grant):
                return None

            app = await self._build(checker)
            try:
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="device"
                )
                grant = {
                    "kind": "device",
                    "device_id": "dv3_" + "1" * 32,
                    "scope_id": PLATFORM_ID,
                    "character_id": role.character_id,
                    "subject_id": "10001",
                }
                task = asyncio.create_task(
                    app.chat.execute(actor, "req-revoke-2", "帮我写篇日记", grant=grant)
                )
                await asyncio.wait_for(app._runner.started.wait(), timeout=5)
                app._runner.gate.set()
                result = await asyncio.wait_for(task, timeout=10)

                self.assertEqual(result.status, "completed")
                self.assertEqual(app._runner.dispatched, ["diary_write"])
                history = await app._history.load(actor.conversation_id, 10)
                self.assertEqual(len(history), 2)
            finally:
                await app.close()

        asyncio.run(run())

    def test_qq_turn_is_not_cancelled_by_device_revoke(self) -> None:
        """QQ 回合没有 grant：设备撤销不误伤它。"""

        async def run():
            state = {"revoked": False}

            async def checker(actor, turn_id, grant):
                if state["revoked"] and grant.get("kind") == "device":
                    raise errors.forbidden("设备绑定已撤销，本回合终止")

            app = await self._build(checker)
            try:
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="qq"
                )
                task = asyncio.create_task(
                    app.chat.execute(actor, "req-revoke-3", "在吗")
                )
                await asyncio.wait_for(app._runner.started.wait(), timeout=5)
                state["revoked"] = True
                app._runner.gate.set()
                result = await asyncio.wait_for(task, timeout=10)
                self.assertEqual(result.status, "completed")
            finally:
                await app.close()

        asyncio.run(run())

    def test_grant_record_keeps_no_credential(self) -> None:
        """账本里只落标识，凭据字段一律不落盘。"""

        async def run():
            async def checker(actor, turn_id, grant):
                return None

            app = await self._build(checker)
            try:
                role = await make_role(app, scope_id=PLATFORM_ID)
                actor = await app.actors.for_subject(
                    PLATFORM_ID, role.character_id, "10001", channel="device"
                )
                grant = {
                    "kind": "device",
                    "device_id": "dv3_" + "2" * 32,
                    "scope_id": PLATFORM_ID,
                    "character_id": role.character_id,
                    "subject_id": "10001",
                    "credential": "denia3.SHOULD-NOT-BE-STORED",
                }
                app._runner.gate.set()      # 直接放行模型，别等超时
                await app.chat.execute(actor, "req-revoke-4", "在吗", grant=grant)
                record = next(iter(app._ledger._by_turn.values()))
                stored = record.get("grant") or {}
                self.assertEqual(stored.get("device_id"), "dv3_" + "2" * 32)
                self.assertNotIn("credential", stored)
                blob = str(record)
                self.assertNotIn("denia3.", blob)
            finally:
                await app.close()

        asyncio.run(run())


class DeviceBindingActiveTests(unittest.TestCase):
    """接线层：``check_device_grant`` 认的是**真实设备台账**。"""

    def _wiring(self, tmp_path):
        import sys
        import types

        from core.pet_state.v3_devices import V3DeviceStore
        from integration.companion import CompanionWiring

        sys.modules.setdefault("plugin_under_test", types.ModuleType("plugin_under_test"))

        class _Host:
            context = None
            enabled = True
            pet_bridge = {"enabled": True, "host": "127.0.0.1", "port": 0, "agent_id": "yaya"}
            companion = {
                "enabled": True, "provider_id": "",
                "default_characters": {"legacy": "char_x"},
                "max_tool_steps": 8, "turn_timeout_seconds": 90,
            }

            def __init__(self, root):
                self._root = root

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

            def resolve(self, scope_id):
                return self if scope_id == "legacy" else None

            def companion_data_root(self):
                return self._root / "companion"

            def _now(self):
                return datetime.now(timezone.utc)

        devices = V3DeviceStore(tmp_path / "companion" / "devices" / "companion-devices.json")
        host = _Host(tmp_path)
        return CompanionWiring(host, devices), devices

    def test_revoked_binding_fails_grant_check(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="denia-grant-") as directory:
            from pathlib import Path

            wiring, devices = self._wiring(Path(directory))
            issued = devices.issue(
                name="测试设备",
                binding={"scope_id": "legacy", "character_id": "char_x", "subject_id": "10001"},
                permissions=["chat:write", "turn:read", "state:read"],
                now=datetime.now(timezone.utc),
            )
            grant = {
                "kind": "device",
                "device_id": issued["device_id"],
                "scope_id": "legacy",
                "character_id": "char_x",
                "subject_id": "10001",
            }

            async def run():
                # 还没撤销：复核通过
                await wiring.check_device_grant(None, "turn-1", grant)
                # 撤销后：复核必须失败
                devices.revoke(issued["device_id"])
                with self.assertRaises(errors.CompanionError) as caught:
                    await wiring.check_device_grant(None, "turn-1", grant)
                self.assertEqual(caught.exception.code, "forbidden")

            asyncio.run(run())

    def test_non_device_grant_is_ignored(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="denia-grant-") as directory:
            from pathlib import Path

            wiring, _ = self._wiring(Path(directory))

            async def run():
                await wiring.check_device_grant(None, "turn-1", {})
                await wiring.check_device_grant(None, "turn-1", {"kind": "qq"})

            asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
