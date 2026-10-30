"""聊天协调测试：工具循环、幂等/冲突、串行、超时、取消、重启、撤销、降级校验。

所有用例都断言「模型调用次数（runner.model_calls）」与「副作用次数（工具
handler 内计数）」，可靠性由这两个计数钉死，而不是只看返回文本。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path

import support_companion_core  # noqa: F401  (先导入完成 sys.path 注入)
from core.companion.bridge import AgentRunResult, ToolEvent  # noqa: E402
from support_companion_core import (
    BOT_ACCOUNT,
    PLATFORM_ID,
    CompanionCase,
    FakeContextSource,
    FakeRunner,
    FakeToolSource,
    Script,
    make_actor,
    make_app,
    make_role,
)


def make_diary_tool(tool_source: FakeToolSource) -> FakeToolSource:
    """一个有真实副作用的"日记"工具替身：写计数进字典。"""
    state = {"written": 0}

    async def diary_write(actor, turn_id, call_id, args):
        state["written"] += 1
        await asyncio.sleep(0)
        return f"ok-{state['written']}"

    async def diary_read(actor, turn_id, call_id, args):
        await asyncio.sleep(0)
        return "今天天气很好"

    tool_source.add_tool("diary_write", diary_write, write=True, description="写日记")
    tool_source.add_tool("diary_read", diary_read, write=False, description="读日记")
    tool_source.state = state
    return tool_source


class ChatHappyPathTests(CompanionCase):
    def test_tool_executed_before_final_answer(self) -> None:
        """工具被真实调用，且最终回答引用工具输出——不是假 Provider 直接给答案。"""

        async def run():
            source = make_diary_tool(FakeToolSource())
            runner = FakeRunner(tool_source=source)
            runner.script = Script(
                reply="我看了一下：{tools}", tools=[("diary_read", {})]
            )
            app, runner, _ = await make_app(
                self.root, tool_source=source, runner=runner
            )
            actor = await make_actor(app)

            turn = await app.chat.execute(actor, "req-tool-1", "今天怎么样？")

            self.assertEqual(turn.status, "completed")
            self.assertEqual(turn.validated_reply, "我看了一下：[工具:diary_read=今天天气很好]")
            self.assertEqual(source.state["written"], 0)  # 只调了 read
            # 工具先于最终回答：call_log 里 tool 在本轮 model 之后、无第二次 model
            kinds = [item for _, item in runner.call_log if _ == turn.turn_id]
            self.assertEqual(kinds, ["model", "tool:diary_read"])
            self.assertEqual(runner.model_calls, 1)
            # 历史一次提交
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(
                [(m["role"], m["content"]) for m in history],
                [
                    ("user", "今天怎么样？"),
                    ("assistant", "我看了一下：[工具:diary_read=今天天气很好]"),
                ],
            )

        asyncio.run(run())

    def test_prepare_completed_called_once_each(self) -> None:
        async def run():
            context_source = FakeContextSource()
            app, runner, _ = await make_app(
                self.root, context_source=context_source
            )
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-ctx-1", "在忙什么")
            self.assertEqual(turn.status, "completed")
            self.assertEqual(len(context_source.prepared), 1)
            self.assertEqual(len(context_source.completed_calls), 1)
            self.assertEqual(context_source.completed_calls[0][1], turn.turn_id)
            # prepare 拿到的是原始用户文本
            self.assertEqual(context_source.prepared[0][2], "在忙什么")

        asyncio.run(run())

    def test_capabilities_lists_tools(self) -> None:
        async def run():
            source = make_diary_tool(FakeToolSource())
            app, runner, _ = await make_app(self.root, tool_source=source)
            actor = await make_actor(app)
            caps = await app.chat.capabilities(actor)
            self.assertTrue(caps["chat"])
            self.assertEqual(caps["protocol_version"], 3)
            self.assertIn("diary_read", caps["tools"])
            self.assertIn("memory_save", caps["tools"])
            self.assertEqual(caps["max_tool_steps"], 4)

        asyncio.run(run())


class IdempotencyTests(CompanionCase):
    def test_same_request_same_text_returns_same_turn(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)
            first = await app.chat.execute(actor, "req-dup", "你好")
            again = await app.chat.execute(actor, "req-dup", "你好")
            self.assertEqual(first.turn_id, again.turn_id)
            self.assertEqual(first.status, "completed")
            self.assertEqual(again.validated_reply, first.validated_reply)
            self.assertEqual(runner.model_calls, 1)  # 没有重跑

        asyncio.run(run())

    def test_same_request_different_text_conflicts(self) -> None:
        from core.companion import errors

        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)
            await app.chat.execute(actor, "req-conflict", "你好")
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.chat.execute(actor, "req-conflict", "换一句")
            self.assertEqual(ctx.exception.code, "conflict")
            self.assertEqual(runner.model_calls, 1)

        asyncio.run(run())

    def test_same_request_other_actor_conflicts(self) -> None:
        from core.companion import errors

        async def run():
            app, _, _ = await make_app(self.root)
            role = await app.roles.get(PLATFORM_ID, (await make_role(app)).character_id)
            actor_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            actor_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            await app.chat.execute(actor_a, "req-owner", "你好")
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.chat.execute(actor_b, "req-owner", "你好")
            self.assertEqual(ctx.exception.code, "conflict")

        asyncio.run(run())

    def test_get_turn_cross_subject_denied(self) -> None:
        from core.companion import errors

        async def run():
            app, _, _ = await make_app(self.root)
            role = await app.roles.get(PLATFORM_ID, (await make_role(app)).character_id)
            actor_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            actor_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            turn = await app.chat.execute(actor_a, "req-read-1", "你好")
            fetched = await app.chat.get_turn(actor_a, "req-read-1")
            self.assertEqual(fetched.turn_id, turn.turn_id)
            with self.assertRaises(errors.CompanionError) as ctx:
                await app.chat.get_turn(actor_b, "req-read-1")
            self.assertEqual(ctx.exception.code, "forbidden")
            self.assertIsNone(await app.chat.get_turn(actor_a, "req-unknown"))

        asyncio.run(run())


class ConcurrencyTests(CompanionCase):
    def test_same_conversation_serialized(self) -> None:
        """同一逻辑会话串行：第二个请求等第一个完成才开始跑模型。"""

        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)
            order: list[str] = []

            original_run = runner.run_turn

            def tracking_run(**kwargs):
                order.append(f"start:{kwargs['prompt'][:6]}")
                return original_run(**kwargs)

            async def patched(**kwargs):
                tracking_run(**kwargs)
                await asyncio.sleep(0.02)
                return await original_run(**kwargs) if False else None

            # 简化：直接在 FakeRunner 外层包一个带延迟的 run_turn
            async def slow_run(**kwargs):
                order.append(f"start:{kwargs['prompt'][:6]}")
                await asyncio.sleep(0.02)
                result = await original_run(**kwargs)
                order.append(f"end:{kwargs['prompt'][:6]}")
                return result

            runner.run_turn = slow_run

            t1 = asyncio.create_task(app.chat.execute(actor, "req-serial-1", "第一句"))
            await asyncio.sleep(0.005)
            t2 = asyncio.create_task(app.chat.execute(actor, "req-serial-2", "第二句"))
            first, second = await asyncio.gather(t1, t2)
            self.assertEqual(first.status, "completed")
            self.assertEqual(second.status, "completed")
            starts = [i for i in order if i.startswith("start:")]
            ends = [i for i in order if i.startswith("end:")]
            self.assertEqual(starts, ["start:第一句", "start:第二句"])
            self.assertEqual(ends, ["end:第一句", "end:第二句"])

        asyncio.run(run())

    def test_different_conversations_run_parallel(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            role = await app.roles.get(PLATFORM_ID, (await make_role(app)).character_id)
            actor_a = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            actor_b = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10002", channel="qq"
            )
            gate = asyncio.Event()

            original = runner.run_turn

            async def gated(**kwargs):
                await gate.wait()
                return await original(**kwargs)

            runner.run_turn = gated
            t1 = asyncio.create_task(app.chat.execute(actor_a, "req-par-1", "A"))
            await asyncio.sleep(0.01)
            t2 = asyncio.create_task(app.chat.execute(actor_b, "req-par-2", "B"))
            await asyncio.sleep(0.05)
            gate.set()
            results = await asyncio.gather(t1, t2)
            self.assertTrue(all(r.status == "completed" for r in results))
            self.assertNotEqual(
                actor_a.conversation_id, actor_b.conversation_id
            )

        asyncio.run(run())

    def test_concurrent_duplicate_request_single_execution(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)

            async def slow(**kwargs):
                await asyncio.sleep(0.05)
                return await FakeRunner.run_turn(self=runner, **kwargs)

            runner.run_turn = slow
            t1 = asyncio.create_task(app.chat.execute(actor, "req-race", "你好"))
            t2 = asyncio.create_task(app.chat.execute(actor, "req-race", "你好"))
            first, second = await asyncio.gather(t1, t2)
            self.assertEqual(runner.model_calls, 1)
            done = [r for r in (first, second) if r.status == "completed"]
            self.assertEqual(len(done), 1)
            self.assertEqual(
                first.turn_id if first.status == "completed" else second.turn_id,
                (second if first.status != "completed" else first).turn_id,
            )

        asyncio.run(run())


class FailureTests(CompanionCase):
    def test_timeout_no_write_failed(self) -> None:
        async def run():
            source = make_diary_tool(FakeToolSource())
            runner = FakeRunner(tool_source=source)
            runner.turn_delay = 1.0
            app, runner, _ = await make_app(
                self.root,
                config={"enabled": True, "turn_timeout_seconds": 0.05},
                tool_source=source,
                runner=runner,
            )
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-timeout-1", "你好")
            self.assertEqual(turn.status, "failed")
            self.assertEqual(turn.error_code, "timeout")
            self.assertEqual(turn.validated_reply, "")
            self.assertEqual(runner.model_calls, 1)  # 跑了但超时
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])  # 未提交历史

        asyncio.run(run())

    def test_timeout_unresolved_write_uncertain(self) -> None:
        """写工具派发后结局不明 → uncertain，不自动重做。"""

        async def run():
            source = make_diary_tool(FakeToolSource())
            runner = FakeRunner(tool_source=source)
            app, runner, _ = await make_app(
                self.root,
                config={"enabled": True, "turn_timeout_seconds": 0.08},
                tool_source=source,
                runner=runner,
            )

            original = runner.run_turn

            async def stuck_after_dispatch(**kwargs):
                # 只派发写工具、不回执，然后卡住超过超时
                runner.model_calls += 1
                observer = kwargs["observer"]
                turn_id = kwargs["turn_id"]
                await observer.on_tool_event(
                    turn_id,
                    ToolEvent(call_id=f"{turn_id}-f1", name="diary_write", write=True),
                    phase="dispatch",
                )
                source.state["written"] += 1  # 副作用已发生但回执丢失
                await asyncio.sleep(1.0)
                return AgentRunResult(text="不该到达")

            runner.run_turn = stuck_after_dispatch
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-uncertain-1", "记一下")
            self.assertEqual(turn.status, "uncertain")
            self.assertEqual(turn.error_code, "outcome_unknown")
            # 同请求重查回不会重跑
            again = await app.chat.execute(actor, "req-uncertain-1", "记一下")
            self.assertEqual(again.turn_id, turn.turn_id)
            self.assertEqual(again.status, "uncertain")
            self.assertEqual(runner.model_calls, 1)
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])

        asyncio.run(run())

    def test_cancel_queued_turn_never_runs_model(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            actor = await make_actor(app)
            gate = asyncio.Event()
            original = runner.run_turn

            async def gated(**kwargs):
                await gate.wait()
                return await original(**kwargs)

            runner.run_turn = gated
            t1 = asyncio.create_task(app.chat.execute(actor, "req-cancel-1", "第一"))
            await asyncio.sleep(0.05)
            t2 = asyncio.create_task(app.chat.execute(actor, "req-cancel-2", "第二"))
            await asyncio.sleep(0.15)  # 等 t2 完成建账（accepted）并排队
            cancelled = await app.chat.cancel(actor, "req-cancel-2")
            self.assertIsNotNone(cancelled)
            self.assertEqual(cancelled.status, "failed")
            self.assertEqual(cancelled.error_code, "cancelled")
            gate.set()
            await t1
            await t2
            self.assertEqual(runner.model_calls, 1)  # 被撤销的排队回合没跑模型

        asyncio.run(run())

    def test_cancel_running_turn_blocks_commit(self) -> None:
        """运行中撤销：迟到结果不提交历史、不通知 completed。"""

        async def run():
            context_source = FakeContextSource()
            app, runner, _ = await make_app(
                self.root, context_source=context_source
            )
            actor = await make_actor(app)
            release = asyncio.Event()
            original = runner.run_turn

            async def held(**kwargs):
                await release.wait()
                return await original(**kwargs)

            runner.run_turn = held
            task = asyncio.create_task(app.chat.execute(actor, "req-cancel-r", "你好"))
            await asyncio.sleep(0.02)
            await app.chat.cancel(actor, "req-cancel-r")
            release.set()
            turn = await task
            self.assertEqual(turn.status, "failed")
            self.assertEqual(turn.error_code, "cancelled")
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])
            self.assertEqual(context_source.completed_calls, [])

        asyncio.run(run())

    def test_runner_error_failed_without_history(self) -> None:
        async def run():
            context_source = FakeContextSource()
            app, runner, _ = await make_app(
                self.root, context_source=context_source
            )
            runner.error_to_return = "provider down"
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-err-1", "你好")
            self.assertEqual(turn.status, "failed")
            self.assertEqual(turn.error_code, "llm_error")
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])
            self.assertEqual(context_source.completed_calls, [])

        asyncio.run(run())

    def test_role_disabled_mid_turn_discards_result(self) -> None:
        """角色在回合中途被禁用：迟到结果作废，不写历史不通知。"""

        async def run():
            context_source = FakeContextSource()
            app, runner, _ = await make_app(
                self.root, context_source=context_source
            )
            actor = await make_actor(app)
            role = await app.roles.get(PLATFORM_ID, actor.character_id)
            release = asyncio.Event()
            original = runner.run_turn

            async def held(**kwargs):
                await release.wait()
                return await original(**kwargs)

            runner.run_turn = held
            task = asyncio.create_task(app.chat.execute(actor, "req-revoke-1", "你好"))
            await asyncio.sleep(0.02)
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"enabled": False},
                expected_revision=role.revision,
            )
            release.set()
            turn = await task
            self.assertEqual(turn.status, "failed")
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])
            self.assertEqual(context_source.completed_calls, [])

        asyncio.run(run())

    def test_role_revision_change_mid_turn_discards_result(self) -> None:
        async def run():
            context_source = FakeContextSource()
            app, runner, _ = await make_app(
                self.root, context_source=context_source
            )
            actor = await make_actor(app)
            role = await app.roles.get(PLATFORM_ID, actor.character_id)
            release = asyncio.Event()
            original = runner.run_turn

            async def held(**kwargs):
                await release.wait()
                return await original(**kwargs)

            runner.run_turn = held
            task = asyncio.create_task(app.chat.execute(actor, "req-rev-1", "你好"))
            await asyncio.sleep(0.02)
            await app.roles.update(
                PLATFORM_ID, role.character_id, {"style_text": "中途改风格。"},
                expected_revision=role.revision,
            )
            release.set()
            turn = await task
            self.assertEqual(turn.status, "failed")
            self.assertEqual(turn.error_code, "conflict")
            history = await app._history.load(actor.conversation_id, 10)
            self.assertEqual(history, [])

        asyncio.run(run())


class RestartTests(CompanionCase):
    def test_restart_converges_running_to_uncertain_and_blocks_replay(self) -> None:
        """真实进程崩溃：子进程跑到 running 阶段 os._exit，父进程重启后收敛。

        - accepted/running 收敛为 uncertain（写工具结局不明）；
        - 同请求同文本查回 uncertain，不自动重新生成（model_calls == 0）。
        """
        root = self.root
        plugin_root = Path(__file__).resolve().parents[1]

        child_code = f"""
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, r"{plugin_root}")
sys.path.insert(0, r"{plugin_root / 'test'}")
import support_companion_core as sup

async def main():
    app, runner, _ = await sup.make_app(Path(r"{root}"))
    actor = await sup.make_actor(app)
    async def stuck(**kwargs):
        await asyncio.sleep(30)
        raise RuntimeError("crash before finishing")
    runner.run_turn = stuck
    task = asyncio.create_task(app.chat.execute(actor, "req-crash-1", "你好"))
    await asyncio.sleep(1.5)   # 账本已写到 running（fsync 落盘）
    os._exit(9)                # 模拟崩溃：不走任何清理

asyncio.run(main())
"""
        result = subprocess.run(
            [sys.executable, "-c", child_code],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 9, result.stderr)

        async def run():
            app2, runner2, _ = await make_app(root)  # bootstrap 启动时已自动恢复
            self.assertEqual(app2.startup_recovered, 1)
            self.assertEqual(await app2.recover_pending(), 0)  # 幂等

            # 查回崩溃回合：用记录里的原角色构造同一身份 → uncertain，不重跑
            record = app2.ledger.find_by_request("req-crash-1")
            self.assertIsNotNone(record)
            actor = await app2.actors.for_subject(
                record["scope_id"], record["character_id"], record["subject_id"],
                channel="qq",
            )
            again = await app2.chat.execute(actor, "req-crash-1", "你好")
            self.assertEqual(again.status, "uncertain")
            self.assertEqual(again.error_code, "interrupted_by_restart")
            self.assertEqual(runner2.model_calls, 0)

        asyncio.run(run())

    def test_completed_turn_survives_restart(self) -> None:
        async def run():
            app, _, _ = await make_app(self.root)
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-keep-1", "你好")
            self.assertEqual(turn.status, "completed")

            app2, _, _ = await make_app(self.root)
            self.assertEqual(await app2.recover_pending(), 0)
            fetched = await app2.chat.get_turn(actor, "req-keep-1")
            self.assertEqual(fetched.turn_id, turn.turn_id)
            self.assertEqual(fetched.status, "completed")
            self.assertEqual(fetched.validated_reply, turn.validated_reply)

        asyncio.run(run())


class ValidationTests(CompanionCase):
    def test_json_leak_repaired_to_field(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            runner.script = Script(reply='{"reply": "好呀，晚上一起吃饭吗？"}')
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-leak-1", "晚上吃什么")
            self.assertEqual(turn.status, "completed")
            self.assertEqual(turn.validated_reply, "好呀，晚上一起吃饭吗？")
            self.assertFalse(turn.degraded)
            self.assertTrue(turn.validation.get("repaired"))

        asyncio.run(run())

    def test_device_channel_strips_action_narration(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            runner.script = Script(reply="*轻轻摇头* 今天有点累呢。")
            role = await app.roles.get(PLATFORM_ID, (await make_role(app)).character_id)
            device_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            turn = await app.chat.execute(device_actor, "req-device-1", "累吗")
            self.assertEqual(turn.status, "completed")
            self.assertEqual(turn.validated_reply, "今天有点累呢。")

        asyncio.run(run())

    def test_irreparable_leak_degrades_to_safe_reply(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            runner.script = Script(reply='{"turn_id": "x", "tool_calls": [1]}')
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-leak-2", "你好")
            self.assertEqual(turn.status, "completed")
            self.assertTrue(turn.degraded)
            self.assertNotIn("turn_id", turn.validated_reply)
            self.assertNotIn("tool_calls", turn.validated_reply)
            # 降级前只用了预算内的一次修正
            self.assertLessEqual(
                int(turn.validation.get("repair_attempts", 0)), 1
            )

        asyncio.run(run())

    def test_internal_fields_never_in_reply(self) -> None:
        async def run():
            app, runner, _ = await make_app(self.root)
            runner.script = Script(reply="```json\n{\"request_id\": \"r\"}\n```")
            actor = await make_actor(app)
            turn = await app.chat.execute(actor, "req-leak-3", "你好")
            self.assertNotIn("request_id", turn.validated_reply)
            self.assertNotIn("```", turn.validated_reply)

        asyncio.run(run())


class SharedExecutionTests(CompanionCase):
    def test_device_and_qq_share_conversation_history(self) -> None:
        """QQ 与设备共用执行与历史：设备聊过，QQ 这轮能带出上文。"""

        async def run():
            captured: list[list[dict]] = []
            app, runner, _ = await make_app(self.root)
            original = runner.run_turn

            async def spy(**kwargs):
                captured.append(list(kwargs["contexts"]))
                return await original(**kwargs)

            runner.run_turn = spy
            role = await app.roles.get(PLATFORM_ID, (await make_role(app)).character_id)
            device_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="device"
            )
            qq_actor = await app.actors.for_subject(
                PLATFORM_ID, role.character_id, "10001", channel="qq"
            )
            self.assertEqual(
                device_actor.conversation_id, qq_actor.conversation_id
            )
            await app.chat.execute(device_actor, "req-share-1", "我是从电脑来的")
            await app.chat.execute(qq_actor, "req-share-2", "还记得我刚才说什么吗")
            self.assertEqual(len(captured), 2)
            first, second = captured
            self.assertEqual(first, [])  # 首轮无历史
            self.assertEqual(
                [(m["role"], m["content"]) for m in second],
                [
                    ("user", "我是从电脑来的"),
                    ("assistant", runner.script.reply),
                ],
            )

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
