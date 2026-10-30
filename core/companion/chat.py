"""聊天协调：身份 → 一次执行（上下文→获准工具循环→输出校验→一次提交）→ 通知。

职责与不变式（契约三/五）：
- 所有入口（QQ 适配器、设备 HTTP）都调用 :meth:`ChatService.execute`；
- 同一逻辑会话（conversation_id）串行：per-conversation ``asyncio.Lock``；
- request_id 持久去重：同 Actor 同文本查回既有回合，不同文本 conflict，
  跨 Actor 使用同一 request_id 拒绝；
- 活跃回合在开始时冻结内核配置与角色 revision，configure/改角色不使
  旧回合转向另一个角色；提交前复核（角色禁用/修订变化/撤销 → 丢弃结果）；
- 超时/取消/重启：写工具结局不明 → ``uncertain``（不自动重做），
  否则 ``failed``；重启后 accepted/running 收敛为 uncertain；
- 历史只有一个写入者（本服务的 :meth:`history.append`）；
- ``context_source.completed`` 每回合恰好调用一次（B 以 turn_id 去重）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from .._log import logger
from . import errors, validation
from .bridge import AgentRunner, ToolEvent
from .config import KernelConfig
from .history import HistoryStore
from .roles import RoleService
from .storage import utc_now
from .turnstore import TurnLedger, text_fingerprint
from .types import Actor, TurnResult

HISTORY_MESSAGE_LIMIT = 40
"""带进本轮请求的最大历史消息条数（commit 仍是完整追加，不截断已存历史）。"""

GRANT_KEYS = ("kind", "device_id", "scope_id", "character_id", "subject_id")
"""回合授权凭据里允许落账的键（**只有标识，没有任何凭据**）。"""


def normalize_grant(grant) -> dict:
    """把入口给的授权凭据洗成**可落账的最小事实**。

    只保留标识类字段（设备/实例/角色/主体），**不保存任何凭据**——
    账本是明文 JSONL，凭据进去就等于抄一份到磁盘上。
    """
    if not isinstance(grant, dict):
        return {}
    clean: dict = {}
    for key in GRANT_KEYS:
        value = grant.get(key)
        if isinstance(value, str) and value:
            clean[key] = value
    return clean


class _TurnGuard:
    """回合授权复核：执行前、每个工具派发前、提交前各跑一遍。"""

    def __init__(
        self,
        roles: RoleService,
        ledger: TurnLedger,
        config_getter: Callable[[], KernelConfig],
        closing_flag: Callable[[], bool],
        grant_checker: Callable[[Actor, str, dict], Any] | None = None,
    ) -> None:
        self._roles = roles
        self._ledger = ledger
        self._config_getter = config_getter
        self._closing_flag = closing_flag
        self._grant_checker = grant_checker

    async def check(
        self, actor: Actor, turn_id: str, character_revision: int, grant: dict | None = None
    ) -> None:
        if self._closing_flag():
            raise errors.unavailable("内核正在关闭，暂停新回合")
        config = self._config_getter()
        if not config.enabled:
            raise errors.unavailable("陪伴内核已停用")
        role = await self._roles.get(actor.scope_id, actor.character_id)
        if role is None:
            raise errors.not_found("该实例下没有这个角色")
        if not role.enabled:
            raise errors.forbidden("角色已禁用，本回合终止")
        if role.revision != character_revision:
            raise errors.conflict("角色定义已变更，旧回合结果作废")
        record = self._ledger.get_by_turn(turn_id)
        if record is None:
            raise errors.not_found("回合记录不存在")
        if record.get("cancelled"):
            raise errors.conflict("回合已撤销")
        if self._grant_checker is not None:
            # 外部授权（设备绑定等）的复核：撤销后在途回合必须终止。
            await self._grant_checker(actor, turn_id, dict(grant or {}))


class _LedgerObserver:
    """工具派发记账 + 派发前授权复核；抛 CompanionError 即中止工具循环。"""

    def __init__(
        self,
        guard: _TurnGuard,
        ledger: TurnLedger,
        actor: Actor,
        revision: int,
        grant: dict | None = None,
    ) -> None:
        self._guard = guard
        self._ledger = ledger
        self._actor = actor
        self._revision = revision
        self._grant = dict(grant or {})

    async def on_tool_event(self, turn_id: str, event: ToolEvent, *, phase: str) -> None:
        if phase == "dispatch":
            await self._guard.check(self._actor, turn_id, self._revision, self._grant)
            await self._ledger.add_tool_call(turn_id, event.call_id, event.name, event.write)
        elif phase == "result":
            try:
                await self._ledger.resolve_tool_call(turn_id, event.call_id)
            except KeyError:  # pragma: no cover - 账本缺行不影响工具返回
                logger.warning(f"[companion] 工具回执找不到回合记录: {turn_id}/{event.call_id}")


class ChatService:
    def __init__(
        self,
        *,
        roles: RoleService,
        memories,
        history: HistoryStore,
        ledger: TurnLedger,
        runner: AgentRunner,
        config_getter: Callable[[], KernelConfig],
        context_source=None,
        closing_flag: Callable[[], bool] | None = None,
        grant_checker: Callable[[Actor, str, dict], Any] | None = None,
    ) -> None:
        self._roles = roles
        self._memories = memories
        self._history = history
        self._ledger = ledger
        self._runner = runner
        self._config_getter = config_getter
        self._context_source = context_source
        self._closing_flag = closing_flag or (lambda: False)
        self._grant_checker = grant_checker
        self._conv_locks: dict[str, asyncio.Lock] = {}
        self._guard = _TurnGuard(
            roles, ledger, config_getter, self._closing_flag, grant_checker
        )

    # -- 扩展：供 adapters 的写工具执行前复核授权 -------------------------------

    async def ensure_turn_active(self, actor: Actor, turn_id: str) -> None:
        """工具（尤其写工具）执行前的授权复核：角色禁用/修订变化/撤销/设备解绑 → 拒绝。"""
        record = self._ledger.get_by_turn(str(turn_id or ""))
        if record is None:
            raise errors.not_found("回合记录不存在")
        if not self._same_owner(record, actor):
            raise errors.forbidden("回合与身份不匹配")
        await self._guard.check(
            actor,
            record["turn_id"],
            int(record.get("character_revision", 0)),
            dict(record.get("grant") or {}),
        )
        if record.get("status") not in ("accepted", "running"):
            raise errors.conflict("回合不在运行中，拒绝写操作")

    # -- 对外 API（契约） -----------------------------------------------------

    async def execute(
        self, actor: Actor, request_id: str, text: str, *, grant: dict | None = None
    ) -> TurnResult:
        if self._closing_flag():
            raise errors.unavailable("陪伴内核已关闭")
        if not isinstance(request_id, str) or not request_id.strip():
            raise errors.invalid_request("request_id 不能为空")
        if not isinstance(text, str) or not text.strip():
            raise errors.invalid_request("消息内容不能为空")
        request_id = request_id.strip()
        text = text.strip()

        config = self._config_getter()
        if not config.enabled:
            raise errors.unavailable("陪伴内核已停用")

        role = await self._roles.get(actor.scope_id, actor.character_id)
        if role is None:
            raise errors.not_found("该实例下没有这个角色")
        if not role.enabled:
            raise errors.forbidden("角色已禁用，暂停新回合")

        # 持久去重：同 request_id 同文本查回；不同文本/不同归属冲突
        existing = self._ledger.find_by_request(request_id)
        if existing is not None:
            self._assert_same_turn_owner(existing, actor)
            fingerprint = text_fingerprint(text)
            if str(existing.get("text_hash", "")) != fingerprint:
                raise errors.conflict(
                    "request_id 已用于不同内容；重试请换新的 request_id"
                )
            return self._snapshot(existing, actor)

        try:
            record = await self._ledger.start_turn(
                {
                    "request_id": request_id,
                    "scope_id": actor.scope_id,
                    "character_id": actor.character_id,
                    "subject_id": actor.subject_id,
                    "conversation_id": actor.conversation_id,
                    "conversation_kind": actor.conversation_kind,
                    "group_id": actor.group_id,
                    "channel": actor.channel,
                    "text": text,
                    "text_hash": text_fingerprint(text),
                    "character_revision": role.revision,
                    "error_code": None,
                    "validation": {},
                    "degraded": False,
                    "validated_reply": "",
                    # 外部授权凭据（设备绑定等）：只存标识，撤销后在途回合终止
                    "grant": normalize_grant(grant),
                }
            )
        except KeyError:
            # 并发同请求：另一任务已建账，直接查回其快照（不重复执行）
            record = self._ledger.find_by_request(request_id)
            if record is None:  # pragma: no cover - 理论不可达
                raise errors.conflict("request_id 并发冲突")
            return self._snapshot(record, actor)
        turn_id = record["turn_id"]

        lock = self._conv_locks.setdefault(actor.conversation_id, asyncio.Lock())
        async with lock:
            current = self._ledger.get_by_turn(turn_id) or record
            if current.get("cancelled"):
                await self._ledger.update_turn(
                    turn_id, status="failed", error_code="cancelled", finished_at=utc_now()
                )
                return self._snapshot(self._ledger.get_by_turn(turn_id), actor)
            await self._ledger.update_turn(turn_id, status="running")
            return await self._run_turn(
                actor, turn_id, request_id, text, role.revision, config
            )

    async def get_turn(self, actor: Actor, request_id: str) -> TurnResult | None:
        record = self._ledger.find_by_request(str(request_id or ""))
        if record is None:
            return None
        if not self._same_owner(record, actor):
            raise errors.forbidden("不能查看其他主体的回合")
        return self._snapshot(record, actor)

    async def capabilities(self, actor: Actor) -> dict:
        role = await self._roles.get(actor.scope_id, actor.character_id)
        if role is None:
            raise errors.not_found("该实例下没有这个角色")
        config = self._config_getter()
        try:
            tools = list(await self._runner.tool_names(actor))
        except Exception as exc:  # noqa: BLE001 - 工具清单拿不到不算硬失败
            logger.warning(f"[companion] capabilities 工具清单失败: {exc}")
            tools = []
        return {
            "protocol_version": 3,
            "chat": bool(role.enabled and config.enabled),
            "memory": bool(role.enabled and config.enabled),
            "tools": tools,
            "max_tool_steps": config.max_tool_steps,
            "turn_timeout_seconds": config.turn_timeout_seconds,
            "character_id": actor.character_id,
            "character_revision": role.revision,
            "conversation_id": actor.conversation_id,
            "permissions": list(actor.permissions),
        }

    # -- 扩展（非冻结接口，交付记录说明） ---------------------------------------

    async def cancel(self, actor: Actor, request_id: str) -> TurnResult | None:
        """撤销一轮：排队中 → 直接作废；运行中 → 在下一个工具派发/提交闸口收敛。

        已完成的回合不可撤销。
        """
        record = self._ledger.find_by_request(str(request_id or ""))
        if record is None:
            return None
        if not self._same_owner(record, actor):
            raise errors.forbidden("不能撤销其他主体的回合")
        turn_id = record["turn_id"]
        status = record.get("status")
        if status in ("completed", "failed", "uncertain"):
            return self._snapshot(record, actor)
        await self._ledger.update_turn(turn_id, cancelled=True)
        if status == "accepted":
            record = await self._ledger.update_turn(
                turn_id, status="failed", error_code="cancelled", finished_at=utc_now()
            )
        return self._snapshot(self._ledger.get_by_turn(turn_id), actor)

    async def mark_channel_delivered(self, actor: Actor, turn_id: str, channel: str) -> bool:
        """QQ 适配器投递前调用：返回 False = 该渠道已投递过（防平台重发双回）。"""
        record = self._ledger.get_by_turn(str(turn_id or ""))
        if record is None or not self._same_owner(record, actor):
            raise errors.forbidden("回合与身份不匹配")
        return await self._ledger.mark_delivered(turn_id, channel)

    # -- 内部：一轮的执行 ------------------------------------------------------

    async def _run_turn(
        self, actor: Actor, turn_id: str, request_id: str, text: str,
        character_revision: int, config: KernelConfig,
    ) -> TurnResult:
        guard = self._guard
        grant = dict((self._ledger.get_by_turn(turn_id) or {}).get("grant") or {})
        observer = _LedgerObserver(guard, self._ledger, actor, character_revision, grant)

        try:
            await guard.check(actor, turn_id, character_revision, grant)
        except errors.CompanionError as exc:
            return await self._fail(turn_id, exc.code, exc.message, actor)

        try:
            system_prompt = await self._compose_system_prompt(actor, text)
            contexts = await self._load_contexts(actor)
            prompt = await self._compose_prompt(actor, request_id, text)
        except errors.CompanionError as exc:
            # 历史读不到就是读不到：明确失败（回合收敛为 failed），不假装没有历史。
            return await self._fail(turn_id, exc.code, exc.message, actor)

        device = actor.channel == "device"
        try:
            outcome = await asyncio.wait_for(
                self._runner.run_turn(
                    actor=actor,
                    turn_id=turn_id,
                    channel=actor.channel,
                    system_prompt=system_prompt,
                    prompt=prompt,
                    contexts=contexts,
                    max_steps=config.max_tool_steps,
                    observer=observer,
                    allow_tools=True,
                ),
                timeout=config.turn_timeout_seconds,
            )
        except asyncio.TimeoutError:
            return await self._settle_interrupted(
                actor, turn_id, "timeout", "回合超时"
            )
        except asyncio.CancelledError:
            await self._settle_interrupted(
                actor, turn_id, "cancelled", "回合被取消"
            )
            raise
        except errors.CompanionError as exc:
            return await self._fail(turn_id, exc.code, exc.message, actor)
        except Exception as exc:  # noqa: BLE001 - 模型/工具异常 → 按结局分类
            logger.error(f"[companion] 回合执行异常: {exc}")
            return await self._settle_interrupted(
                actor, turn_id, "llm_error", "模型调用失败"
            )

        if outcome.aborted:
            code = outcome.error or "revoked"
            return await self._fail(
                turn_id, code, "回合在执行中被撤销或角色已变更", actor
            )
        if outcome.error:
            return await self._settle_interrupted(
                actor, turn_id, "llm_error", f"模型调用失败: {outcome.error}"
            )

        # 最终输出校验：一次修正机会，超预算即降级
        report = validation.validate_reply(outcome.text, device=device)
        repair_attempts = 0
        if validation.needs_repair(report) and repair_attempts < validation.REPAIR_ATTEMPTS:
            repair_attempts += 1
            try:
                repair_outcome = await asyncio.wait_for(
                    self._runner.run_turn(
                        actor=actor,
                        turn_id=turn_id,
                        channel=actor.channel,
                        system_prompt=system_prompt,
                        prompt=validation.repair_prompt(outcome.text, report["issues"]),
                        contexts=contexts,
                        max_steps=config.max_tool_steps,
                        observer=observer,
                        allow_tools=False,
                    ),
                    timeout=config.turn_timeout_seconds,
                )
                second = validation.validate_reply(repair_outcome.text, device=device)
                if second["ok"]:
                    report = second
                    report["repaired"] = True
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - 修正失败走降级
                logger.warning("[companion] 对白修正失败，走降级文本")

        reply = report["reply"]
        if report["degraded"] or not reply:
            reply = validation.SAFE_FALLBACK_REPLY
            report["degraded"] = True

        # 提交前复核授权（角色禁用/修订变化/撤销/设备解绑 → 结果作废）
        try:
            await guard.check(actor, turn_id, character_revision, grant)
        except errors.CompanionError as exc:
            return await self._fail(turn_id, exc.code, exc.message, actor)

        return await self._commit(
            actor, turn_id, text, reply, report, repair_attempts, character_revision
        )

    async def _commit(
        self,
        actor: Actor,
        turn_id: str,
        text: str,
        reply: str,
        report: dict,
        repair_attempts: int,
        character_revision: int,
    ) -> TurnResult:
        result = TurnResult(
            request_id=str(self._ledger.get_by_turn(turn_id)["request_id"]),
            turn_id=turn_id,
            status="completed",
            character_id=actor.character_id,
            conversation_id=actor.conversation_id,
            validated_reply=reply,
            validation={
                "issues": list(report.get("issues", [])),
                "repaired": bool(report.get("repaired")),
                "repair_attempts": repair_attempts,
                "degraded": bool(report.get("degraded")),
            },
            degraded=bool(report.get("degraded")),
            error_code=None,
            channel=actor.channel,
            scope_id=actor.scope_id,
            subject_id=actor.subject_id,
        )
        try:
            await self._history.append(actor.conversation_id, text, reply)
            await self._ledger.update_turn(turn_id, history_committed=True)
        except Exception as exc:  # noqa: BLE001 - 历史写失败 → failed，不发 completed
            logger.error(f"[companion] 历史提交失败: {exc}")
            return await self._fail(turn_id, "history_write_failed", "历史提交失败", actor)

        await self._ledger.update_turn(
            turn_id,
            status="completed",
            validated_reply=reply,
            validation=result.validation,
            degraded=result.degraded,
            error_code=None,
            finished_at=utc_now(),
        )
        await self._notify_completed(actor, turn_id, character_revision, result)
        return result

    async def _notify_completed(
        self, actor: Actor, turn_id: str, character_revision: int, result: TurnResult
    ) -> None:
        source = self._context_source
        if source is None:
            return
        try:
            await source.completed(actor, result)
            await self._ledger.update_turn(turn_id, completed_notified=True)
        except Exception as exc:  # noqa: BLE001 - B 侧记账失败不影响已完成回合
            logger.warning(f"[companion] context_source.completed 失败: {exc}")

    # -- 内部：失败/中断收敛 ----------------------------------------------------

    async def _fail(
        self, turn_id: str, code: str, message: str, actor: Actor
    ) -> TurnResult:
        record = self._ledger.get_by_turn(turn_id) or {}
        if record.get("cancelled") and code in ("conflict", "forbidden"):
            code = "cancelled"
        await self._ledger.update_turn(
            turn_id, status="failed", error_code=code, fail_message=message,
            finished_at=utc_now(),
        )
        return self._snapshot(self._ledger.get_by_turn(turn_id), actor)

    async def _settle_interrupted(
        self,
        actor: Actor,
        turn_id: str,
        default_code: str,
        message: str,
    ) -> TurnResult:
        """超时/取消/异常的收敛：有结局不明的写工具 → uncertain，否则 failed。"""
        record = self._ledger.get_by_turn(turn_id) or {}
        pending_writes = [
            item
            for item in record.get("tool_calls") or []
            if item.get("write") and item.get("outcome") is None
        ]
        if pending_writes:
            code = "outcome_unknown"
        else:
            code = default_code
        await self._ledger.update_turn(
            turn_id, status="uncertain" if code == "outcome_unknown" else "failed",
            error_code=code, fail_message=message, finished_at=utc_now(),
        )
        return self._snapshot(self._ledger.get_by_turn(turn_id), actor)

    # -- 内部：提示词与上下文 ----------------------------------------------------

    async def _compose_system_prompt(self, actor: Actor, text: str) -> str:
        role = await self._roles.get(actor.scope_id, actor.character_id)
        if role is None:  # 角色在执行途中被移除（服务不提供删除，防御性兜底）
            raise errors.not_found("该实例下没有这个角色")
        sections = [f"你是「{role.display_name}」。"]
        if role.persona_text:
            sections.append(f"【人设】\n{role.persona_text}")
        if role.style_text:
            sections.append(f"【表达风格】\n{role.style_text}")
        if role.relationship_boundaries:
            sections.append(f"【关系边界】\n{role.relationship_boundaries}")
        sections.append(
            "【输出要求】\n"
            "- 只输出说给对方听的口语对白。\n"
            "- 不要 JSON、代码块、工具调用结果、内部字段或系统信息。\n"
            "- 不要用括号或星号写动作、旁白、心理描写。\n"
            "- 记不住的事就直说记不住，不要编造。"
        )
        try:
            digest = await self._memories.digest_for_prompt(actor, query=text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[companion] 记忆摘要失败: {exc}")
            digest = ""
        sections.append(
            "【关于对方的长期记忆（仅供自然参考，不要逐条复述）】\n" + (digest or "（暂无）")
        )
        return "\n\n".join(sections)

    async def _compose_prompt(self, actor: Actor, request_id: str, text: str) -> str:
        prompt = text
        source = self._context_source
        if source is None:
            return prompt
        try:
            payload = await source.prepare(actor, request_id, text)
        except Exception as exc:  # noqa: BLE001 - 生活上下文失败不阻断聊天
            logger.warning(f"[companion] context_source.prepare 失败: {exc}")
            return prompt
        context_text = ""
        if isinstance(payload, dict):
            context_text = str(payload.get("text", "") or "")
        elif isinstance(payload, str):
            context_text = payload
        if context_text.strip():
            prompt = (
                f"{text}\n\n【本轮生活/日记上下文（仅供自然参考，不要复述本段）】\n"
                f"{context_text.strip()}"
            )
        return prompt

    async def _load_contexts(self, actor: Actor) -> list[dict]:
        """读宿主历史。**读失败不静默**——报错并中止本轮。

        旧实现把异常吞成空列表：宿主 DTO 一变（字段改名/形状不同），
        每一轮都从零开始，界面与日志都看不出任何异常，用户只感到"她忘事了"。
        现在读失败＝本轮 unavailable（明确的失败，不是假装没有历史）。
        """
        try:
            return await self._history.load(
                actor.conversation_id, HISTORY_MESSAGE_LIMIT
            )
        except Exception as exc:  # noqa: BLE001 - 任何读取异常都按"读不到"处理
            logger.error(
                "[companion] 历史读取失败（本轮中止，不静默当空历史）：%r", exc
            )
            logger.exception("[companion] 历史读取失败详情")
            raise errors.unavailable("宿主历史读取失败，本轮中止") from exc

    # -- 内部：归属与快照 --------------------------------------------------------

    @staticmethod
    def _same_owner(record: dict, actor: Actor) -> bool:
        return (
            record.get("scope_id") == actor.scope_id
            and record.get("character_id") == actor.character_id
            and record.get("subject_id") == actor.subject_id
            and record.get("conversation_id") == actor.conversation_id
        )

    def _assert_same_turn_owner(self, record: dict, actor: Actor) -> None:
        if not self._same_owner(record, actor):
            raise errors.conflict("request_id 已被其他会话占用")

    def _snapshot(self, record: dict, actor: Actor) -> TurnResult:
        return TurnResult(
            request_id=str(record.get("request_id", "")),
            turn_id=str(record.get("turn_id", "")),
            status=str(record.get("status", "failed")),
            character_id=str(record.get("character_id", actor.character_id)),
            conversation_id=str(record.get("conversation_id", actor.conversation_id)),
            validated_reply=str(record.get("validated_reply", "") or ""),
            validation=dict(record.get("validation") or {}),
            degraded=bool(record.get("degraded", False)),
            error_code=record.get("error_code"),
            channel=str(record.get("channel", actor.channel)),
            scope_id=str(record.get("scope_id", actor.scope_id)),
            subject_id=str(record.get("subject_id", actor.subject_id)),
            tool_calls=[dict(item) for item in record.get("tool_calls") or []],
        )
