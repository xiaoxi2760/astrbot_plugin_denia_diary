"""最终联调验收：真实 A 内核 + B 的 sources/HTTP/日记，合成 Provider。

按《任务书二》联调要求：
- 至少一次 QQ 事件适配往返（A 的真实 ``CompanionQQ.handle_event`` + 合成 runner）；
- 一次 HTTP + 真实内核往返（真监听器、测试内生成的临时凭据）；
- 一次受控日记写工具（B 的真实 ``diary_write`` 工具体经 A 的回合账本记账）；
- 读回同一会话历史与日记，断言回复 / 写入 / 模型调用次数。

模型是合成的（``runner=`` 注入，A 交付记录明示该参数为 B 联调而设），
但内核、回合账本、历史、记忆、日记存储与 HTTP 全是真实实现。
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from datetime import datetime, timezone

import aiohttp

from integration.companion import kernel_config_of
from integration.companion_records import field_of, record_to_dict
from integration.companion_sources import DiaryContextSource, DiaryToolSource, session_from_actor
from support import TmpDirCase
from test_main import PluginCase

KERNEL_CONFIG = {
    "enabled": True,
    "provider_id": "",
    "default_characters": {"personal": "PLACEHOLDER"},
    "max_tool_steps": 8,
    "turn_timeout_seconds": 90,
}
SCOPE = "personal"
SUBJECT = "10001"
REPLY = "（合成回复）今晚星星很亮，我记下来了。"
DIARY_TEXT = "今天陪她看了星星，风很轻。"


class SyntheticRunner:
    """合成 AgentRunner：一次真实工具派发（B 的 diary_write）+ 固定回复。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self.model_calls = 0
        self.text = REPLY

    async def run_turn(self, *, actor, turn_id, channel, system_prompt, prompt,
                       contexts, max_steps, observer, allow_tools=True):
        from core.companion.bridge import ToolEvent

        self.model_calls += 1
        self.last_outcome = ""
        if allow_tools:
            tool_source = self.plugin._companion._tool_source
            tool_set = await tool_source.tools_for(actor, turn_id)
            tool = tool_set.get_tool("diary_write")
            assert tool is not None
            call_id = f"{turn_id}-c1"
            await observer.on_tool_event(turn_id, ToolEvent(call_id=call_id, name="diary_write", write=True), phase="dispatch")
            try:
                outcome = await tool.call(None, text=DIARY_TEXT, mood="安静")
                self.last_outcome = str(outcome)
                assert "写好了" in str(outcome), outcome
            except Exception as error:  # noqa: BLE001 - 记录后原样抛给内核收敛
                self.last_outcome = f"EXC {type(error).__name__}: {error}"
                raise
            await observer.on_tool_event(turn_id, ToolEvent(call_id=call_id, name="diary_write", write=True, outcome="done"), phase="result")
        from core.companion.bridge import AgentRunResult

        return AgentRunResult(text=self.text, tool_events=[])

    async def tool_names(self, actor):
        return ["diary_write"]


class _QQEvent:
    """A 的 QQ 适配器需要的最小事件形状（对照 adapters/companion/qq.py）。

    ⚠️ scope 是**平台实例 ID**（``get_platform_id``），不是机器人账号
    （``get_self_id``）——两者刻意不同，避免"拿账号当实例键"的回归。
    """

    def __init__(self, self_id="10000", sender_id=SUBJECT, text="今晚想听你说话",
                 message_id="msg0001", platform_id=SCOPE):
        self._text = text
        self._extras = {}
        self._self_id = self_id
        self.message_obj = type("M", (), {"message_id": message_id})()

    def get_platform_id(self):
        return SCOPE

    def get_self_id(self):
        return self._self_id

    def get_sender_id(self):
        return SUBJECT

    def is_private_chat(self):
        return True

    def get_group_id(self):
        return ""

    def get_message_str(self):
        return self._text

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def should_call_llm(self, value):
        self._extras["should_call_llm"] = value

    def make_result(self):
        outer = self

        class _Result:
            def message(self, text):
                outer._reply = text
                return self

        return _Result()


class JointAcceptance(PluginCase):
    def plugin(self, **extra):
        return self.make_plugin({
            "love_peers": [SUBJECT],
            "life": {"enabled": False},
            "companion": KERNEL_CONFIG,
            "pet_bridge": {"enabled": True},
            # A 的 QQ 适配器以**平台实例 ID** 为 scope：联调事件的 platform_id=personal，
            # 机器人账号另为一串数字；设备凭据也绑定 personal —— 需要实例隔离把该 scope
            # 注册进管理器。
            "bot_isolation": {"enable": True, "legacy_platform_id": SCOPE},
            **extra,
        })

    async def boot_real_kernel(self, plugin):
        # 全量运行时 sys.modules 里可能残留其他测试注入的同名替身模块（install_fake_kernel /
        # v3 HTTP 测试），import 会被它劫持。联调必须拿到 A 的真实实现：先摘掉替身再按包
        # 路径导入（plugin_under_test 包覆盖整个插件目录，相对导入原样成立）。
        import importlib

        for name in ("plugin_under_test.adapters.companion.bootstrap",
                     "plugin_under_test.adapters.companion",
                     "plugin_under_test.adapters",
                     "adapters.companion.bootstrap",
                     "adapters.companion",
                     "adapters"):
            sys.modules.pop(name, None)
        bootstrap = importlib.import_module("plugin_under_test.adapters.companion.bootstrap")
        create_application = bootstrap.create_application

        config = kernel_config_of(plugin._host_settings.companion)
        # source 先建好再传入：ChatService 构造时持引用，事后替换无效。
        context_source = DiaryContextSource(plugin)
        tool_source = DiaryToolSource(plugin)
        app = await create_application(
            context=None,
            data_root=plugin.companion_data_root(),
            config={**config, "enabled": False},
            context_source=context_source,
            tool_source=tool_source,
            runner=SyntheticRunner(plugin),
            # 与生产接线一致：实例归属由宿主解析（面板/QQ/角色/设备同一把钥匙）
            scope_resolver=plugin._companion.resolve_event_scope,
        )
        role = await app.roles.create(SCOPE, {"display_name": "达妮娅", "persona_text": "联调人设"})
        await app.configure({**config, "default_characters": {SCOPE: role.character_id}})
        plugin._companion._context_source = context_source
        plugin._companion._tool_source = tool_source
        plugin._companion._app = app
        plugin._companion.state = "ready"
        return app, role

    def test_full_roundtrip_qq_http_diary_and_memory(self):
        async def run():
            plugin = self.plugin()
            await plugin.initialize()  # 真实内核在场：门直接就绪
            plugin._companion._app = None  # 换成带合成 runner 的真实内核
            app, role = await self.boot_real_kernel(plugin)
            runner = app._runner
            character_id = role.character_id

            # ---- 1) QQ 事件适配往返（A 的真实 CompanionQQ）----
            event = _QQEvent(message_id="msg0001")
            replies = [item async for item in plugin._companion.relay_event(event)]
            self.assertEqual(len(replies), 1)
            self.assertEqual(event._reply, REPLY)  # MessageEventResult 携带的最终对白
            self.assertEqual(event.get_extra("should_call_llm"), True)
            self.assertTrue(event.get_extra("denia_companion_turn_id"))
            self.assertEqual(runner.model_calls, 1)
            request_id = "qq-personal-msg0001"

            # ---- 2) 同 request_id 幂等：重放事件不建新回合、不再调模型、不重复回复 ----
            replay_event = _QQEvent(message_id="msg0001")
            replay = [item async for item in plugin._companion.relay_event(replay_event)]
            self.assertEqual(len(replay), 0, "平台重发不产生第二条回复（A 的防双回闸）")
            self.assertEqual(runner.model_calls, 1, "replayed event reuses the original turn")

            # ---- 3) 读回同一逻辑会话：历史与日记都在（get_turn 收原始 Actor 对象）----
            actor = await app.actors.for_subject(SCOPE, character_id, SUBJECT, channel="qq")
            turn = await app.chat.get_turn(actor, request_id)
            self.assertIsNotNone(turn)
            self.assertEqual(record_to_dict(turn)["status"], "completed")  # TurnResult → dict 投影
            runtime = plugin._manager.resolve(SCOPE)
            with plugin._bind_runtime(runtime):
                diary = runtime.diary.read_for(session_from_actor(actor), tail=5, now=plugin._now())
            self.assertTrue(diary.get("ok"))
            self.assertIn("看了星星", str(diary.get("text")))

            # ---- 4) context_source 记账恰好一次（prepare/completed 去重）----
            source = plugin._companion._context_source
            self.assertEqual(len(source._prepared), 1, "one turn → one prepare entry")
            self.assertEqual(len(source._completed), 1, "one completed turn → one notification")

            # ---- 5) 持久账本真实落盘 ----
            data_root = plugin.companion_data_root()
            self.assertTrue((data_root / "roles" / SCOPE).is_dir())
            ledger_files = list((data_root / "ledger").glob("turns-*.jsonl"))
            self.assertTrue(ledger_files, "turn ledger written")
            record = json.loads(ledger_files[0].read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["request_id"], request_id)

            # ---- 6) 设备同主体续聊同一逻辑会话 + HTTP 往返（真监听器）----
            device_actor = await app.actors.for_subject(
                SCOPE, character_id, SUBJECT, channel="device")
            self.assertEqual(field_of(device_actor, "conversation_id"),
                             field_of(actor, "conversation_id"),
                             "QQ 与设备同主体解析到同一私聊会话")
            issued = plugin._companion_devices.issue(
                name="联调设备",
                binding={"scope_id": SCOPE, "character_id": character_id, "subject_id": SUBJECT},
                permissions=["chat:write", "turn:read", "state:read"],
                now=datetime.now(timezone.utc),
            )
            from pet_bridge.server import PetStateServer  # noqa: PLC0415
            wiring = plugin._companion
            # 诊断：签发后立刻验证凭据可解析且绑定活跃
            binding = await wiring.v3_authenticate(issued["credential"])
            assert binding, "credential should authenticate right after issue"
            server = PetStateServer(v3_callbacks={
                "authenticate": wiring.v3_authenticate,
                "capabilities": wiring.v3_capabilities,
                "chat": wiring.v3_chat,
                "query": wiring.v3_query,
                "state": wiring.v3_state,
            })
            listener = await server.start("127.0.0.1", 0)
            self.assertTrue(listener["running"], listener)
            try:
                base = f"http://127.0.0.1:{listener['port']}/api/pet/v3"
                headers = {"Authorization": "Bearer " + issued["credential"]}
                async with aiohttp.ClientSession() as client:
                    async with client.post(base + "/chat", headers=headers,
                                           json={"request_id": "req_jointdev01", "text": "早"}) as response:
                        self.assertEqual(response.status, 200)
                        payload = await response.json()
                        self.assertEqual(payload["protocol_version"], 3)
                        self.assertEqual(payload["status"], "completed")
                        self.assertEqual(payload["validated_reply"], REPLY)
                    self.assertEqual(runner.model_calls, 2)
                    # 设备凭据不能访问管理面：监听器上根本没有那些路径
                    async with client.get(base + "/../companion/roles", headers=headers) as response:
                        self.assertEqual(response.status, 404)
            finally:
                await server.stop()

            # ---- 7) 记忆真实写入与读回（A 的 MemoryService，JSONL 落盘）----
            memory = record_to_dict(await app.memories.create(
                device_actor, {"text": "她喜欢桂花", "source": "user"}))
            found = [record_to_dict(item) for item in await app.memories.search(device_actor, "桂花", limit=5)]
            self.assertTrue(any(item.get("memory_id") == memory.get("memory_id") for item in found))
            self.assertTrue(list((data_root / "memories").rglob("*.jsonl")), "memory file written")

            await plugin.terminate()
            self.assertTrue(plugin._companion.app is None or plugin._companion.app.closed)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
