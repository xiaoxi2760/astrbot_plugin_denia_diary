"""真实宿主 SDK 冒烟测试（任务一 A）。

前置：环境已安装 ``astrbot`` 包（本机 4.29.3）。未安装时整文件 skip，
离线替身测试（其余 test_companion_core_*）不受影响。

覆盖的是"接口面真实存在且方向正确"，不发起真实 LLM 请求：
- astrbot.api 的 ToolSet/FunctionTool 与宿主类可导入；
- 合成设备事件是**真实 AstrMessageEvent**，extras/should_call_llm/结果链行为正确；
- HostAgentRunner 组装的是真实 ToolSet（内置记忆工具 + 外部工具合并）；
- 内置记忆工具以真实 FunctionTool 协议（call(run_context, **kwargs)）执行；
- 宿主 Context 关键方法签名存在（防宿主版本漂移）。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import unittest
from pathlib import Path

try:
    import astrbot  # noqa: F401

    HAS_ASTRBOT = True
    from astrbot.api import FunctionTool, ToolSet
except ImportError:  # pragma: no cover - 离线环境
    HAS_ASTRBOT = False
    FunctionTool = ToolSet = None

import support_companion_core  # noqa: F401,E402  (sys.path 注入)
from support_companion_core import (  # noqa: E402
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    make_actor,
    make_app,
    make_qq_event,
    make_role,
)


@unittest.skipUnless(HAS_ASTRBOT, "需要真实 astrbot 包（宿主 SDK）")
class HostSdkSmokeTests(CompanionCase):
    def test_real_toolset_assembly_with_memory_tools(self) -> None:
        from adapters.companion.hostbridge import (
            MEMORY_TOOL_NAMES,
            build_memory_tools,
        )

        async def run():
            app, runner, source = await make_app(self.root)
            actor = await make_actor(app)
            source.add_tool(
                "diary_read",
                lambda a, t, c, args: asyncio.sleep(0, result="ok"),
                write=False,
            )

            from adapters.companion.hostbridge import HostAgentRunner

            host_runner = HostAgentRunner(
                context=None,
                tool_source=source,
                memories=app.memories,
                ensure_active=app.chat.ensure_turn_active,
                config_getter=app.current_config,
            )
            toolset = await host_runner._assemble_tools(actor, "turn-sdk-1")
            self.assertIsInstance(toolset, ToolSet)
            names = [tool.name for tool in toolset.tools]
            for expected in (*MEMORY_TOOL_NAMES, "diary_read"):
                self.assertIn(expected, names)
            # 写标记在真实工具对象上成立
            by_name = {tool.name: tool for tool in toolset.tools}
            self.assertTrue(by_name["memory_save"].denia_write)
            self.assertFalse(by_name["diary_read"].denia_write)
            # 内置记忆工具是真实 FunctionTool（外部工具来自替身 source，
            # 真机上由 B 以真实 ToolSet 提供）
            for name in MEMORY_TOOL_NAMES:
                self.assertIsInstance(by_name[name], FunctionTool)

        asyncio.run(run())

    def test_memory_tools_run_via_real_function_tool_protocol(self) -> None:
        from adapters.companion.hostbridge import build_memory_tools

        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)

            async def guard(a, t):
                return None

            tools = {
                tool.name: tool
                for tool in build_memory_tools(app.memories, actor, "t", guard)
            }
            for tool in tools.values():
                self.assertIsInstance(tool, FunctionTool)
                self.assertTrue(asyncio.iscoroutinefunction(tool.call))

            save_result = await tools["memory_save"].call(None, text="喜欢猫")
            self.assertTrue(json.loads(save_result)["ok"])
            recall_result = await tools["memory_recall"].call(None, query="猫")
            self.assertEqual(len(json.loads(recall_result)["memories"]), 1)

        asyncio.run(run())

    def test_synthetic_device_event_is_real_astr_message_event(self) -> None:
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        from adapters.companion.hostbridge import DeviceEventFactory

        async def run():
            app, _, _ = await make_app(self.root)
            role = await make_role(app)
            actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            event = DeviceEventFactory().build(actor, "turn-x", "你好")
            self.assertIsInstance(event, AstrMessageEvent)
            self.assertTrue(event.is_private_chat())
            self.assertEqual(event.get_sender_id(), "10001")
            self.assertEqual(event.get_extra("denia_companion_turn_id"), "turn-x")
            self.assertEqual(event.get_extra("denia_subject_id"), "10001")
            self.assertTrue(event.unified_msg_origin.startswith("denia_device:"))
            # 方向核实：置 True 才抑制宿主默认 LLM
            event.should_call_llm(True)
            self.assertTrue(event.call_llm)

            # 群聊合成事件
            group_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001",
                channel="device", conversation_kind="group", group_id="g9",
            )
            group_event = DeviceEventFactory().build(group_actor, "turn-y", "嗨")
            self.assertFalse(group_event.is_private_chat())
            self.assertEqual(group_event.get_group_id(), "g9")

        asyncio.run(run())

    def test_qq_adapter_against_real_event_classes(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await make_role(app)
            await app.configure(
                {"enabled": True, "default_characters": {PLATFORM_ID: role.character_id}}
            )
            event = make_qq_event(self_id=BOT_ACCOUNT, sender_id="10001", text="在吗")
            results = [item async for item in app.qq.handle_event(event)]
            self.assertEqual(len(results), 1)
            self.assertTrue(event.call_llm)
            self.assertTrue(event.get_extra("denia_companion_turn_id"))
            text = "".join(
                getattr(part, "text", "") for part in results[0].chain
            )
            self.assertEqual(text, runner.script.reply)

        asyncio.run(run())

    def test_host_context_api_surface_exists(self) -> None:
        """宿主版本漂移守卫：A 依赖的 Context/会话/人设方法真实存在。"""
        from astrbot.core.conversation_mgr import ConversationManager
        from astrbot.core.persona_mgr import PersonaManager
        from astrbot.core.star.context import Context

        for method in ("llm_generate", "tool_loop_agent", "get_current_chat_provider_id"):
            self.assertTrue(callable(getattr(Context, method, None)), method)
        for method in (
            "get_curr_conversation_id",
            "new_conversation",
            "get_conversation",
            "add_message_pair",
        ):
            self.assertTrue(callable(getattr(ConversationManager, method, None)), method)
        for method in ("create_persona", "update_persona", "get_persona"):
            self.assertTrue(callable(getattr(PersonaManager, method, None)), method)
        # tool_loop_agent 的关键参数名（A 的调用按关键字传参）
        params = inspect.signature(Context.tool_loop_agent).parameters
        for name in ("event", "chat_provider_id", "prompt", "system_prompt", "contexts", "tools", "max_steps"):
            self.assertIn(name, params)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
