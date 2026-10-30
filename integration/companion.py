"""陪伴内核（任务一 A）的接线层：启动门、事件转发、v3 设备回调与主动发送。

**生产路径唯一内核来源**是 ``adapters/companion/bootstrap.py`` 的
``create_application``（A 的真实工厂）。内核模块缺失、配置未启用或初始化失败时，
本层进入 ``unavailable`` 状态并把原因写进 ``reason``：设备聊天以 ``unavailable``
拒绝，事件转发不接管（正常交还宿主）——**绝不**用测试替身、固定答复或旧核心兜底。

- ``relay_event``：把事件转给 ``app.qq.handle_event``（A 自己决定接管与去重标记）；
- v3 回调：``v3_authenticate/capabilities/chat/query/state``，供
  ``pet_bridge.v3_http`` 调用；身份全部由服务端凭据绑定构造，客户端不可自报；
- ``deliver_proactive``：主动消息在内核就绪时改走 ``chat.execute`` 生成 +
  ``StarTools.send_message`` 直发——发送成功才记成功。
"""
from __future__ import annotations

import uuid

try:  # 包内 / 顶层上下文（离线单测）双分支，同 web_api 约定
    from ..core import runtime as runtime_mod
    from ..core.companion import errors as companion_errors
    from ..core.pet_state.snapshot import build_snapshot
    from ..core.pet_state.v3_devices import V3DeviceStore
    from ..core.session import Session
    from ..pet_bridge.v3_http import V3BusinessError
except ImportError:  # pragma: no cover
    from core import runtime as runtime_mod
    from core.companion import errors as companion_errors
    from core.pet_state.snapshot import build_snapshot
    from core.pet_state.v3_devices import V3DeviceStore
    from core.session import Session
    from pet_bridge.v3_http import V3BusinessError

from .companion_sources import DiaryContextSource, DiaryToolSource

from .companion_records import field_of, record_to_dict, record_to_dicts, validation_text

KERNEL_CODES = frozenset(
    {"invalid_request", "not_found", "forbidden", "conflict", "unavailable", "uncertain"}
)
"""契约固定的错误码表（A 的 CompanionError 与 v3 error_code 同表）。"""


def kernel_config_of(companion_cfg) -> dict:
    """从配置组读内核 config 键（契约第二节固定的五个键，不做业务扩展）。"""
    cfg = dict(companion_cfg or {})
    return {
        "enabled": cfg.get("enabled"),
        "provider_id": cfg.get("provider_id"),
        "default_characters": cfg.get("default_characters"),
        "max_tool_steps": cfg.get("max_tool_steps", 8),
        "turn_timeout_seconds": cfg.get("turn_timeout_seconds", 90),
    }


def validate_kernel_config(config: dict) -> list[str]:
    """B 侧校验内核 config；有问题返回原因列表（调用方拒绝启动而不是夹紧）。"""
    problems: list[str] = []
    if not isinstance(config.get("enabled"), bool):
        problems.append("companion.enabled 必须是布尔值")
    if not isinstance(config.get("provider_id"), str):
        problems.append("companion.provider_id 必须是字符串（空串＝使用会话宿主模型）")
    mapping = config.get("default_characters")
    if not isinstance(mapping, dict) or any(
        not isinstance(key, str) or not key or not isinstance(value, str) or not value
        for key, value in mapping.items()
    ):
        problems.append("companion.default_characters 必须是 实例ID→角色ID 的非空字符串映射")
    steps = config.get("max_tool_steps")
    if isinstance(steps, bool) or not isinstance(steps, int) or steps <= 0:
        problems.append("companion.max_tool_steps 必须是正整数")
    timeout = config.get("turn_timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        problems.append("companion.turn_timeout_seconds 必须是正数")
    return problems


def error_code_of(error: object) -> str:
    """读契约形状的 ``code``（A 的 CompanionError / 测试替身同形），不认识返回空串。"""
    code = getattr(error, "code", None)
    return str(code) if code in KERNEL_CODES else ""


class CompanionWiring:
    def __init__(self, plugin, devices: V3DeviceStore) -> None:
        self._plugin = plugin
        self._devices = devices
        self._app = None
        self.state = "uninitialized"
        self.reason = "尚未启动"
        self._context_source: DiaryContextSource | None = None
        self._tool_source: DiaryToolSource | None = None

    # ---- 生命周期 ------------------------------------------------------------

    @property
    def app(self):
        return self._app

    @property
    def active(self) -> bool:
        return self.state == "ready" and self._app is not None

    def status(self) -> dict:
        return {
            "state": self.state,
            "reason": self.reason,
            "provider_id": str((kernel_config_of(self._plugin._host_settings.companion).get("provider_id")) or ""),
        }

    def require_app(self):
        if not self.active:
            raise V3BusinessError("unavailable")
        return self._app

    async def start(self) -> None:
        """初始化内核（幂等：已就绪直接返回，不重复创建后台应用）。"""
        if self.active:
            return
        plugin = self._plugin
        host = plugin._host_settings
        if not host.enabled or not bool(host.companion.get("enabled")):
            self.state = "unavailable"
            self.reason = "陪伴聊天内核未启用（配置 companion.enabled）"
            return
        config = kernel_config_of(host.companion)
        problems = validate_kernel_config(config)
        if problems:
            self.state = "unavailable"
            self.reason = "；".join(problems)
            return
        try:
            try:
                from ..adapters.companion.bootstrap import create_application
            except ImportError:  # 顶层上下文（离线单测 / 打包自检）
                from adapters.companion.bootstrap import create_application
        except Exception as error:  # noqa: BLE001 - 内核缺失是明确拒绝，不是兜底
            self.state = "unavailable"
            self.reason = f"陪伴内核模块不可用（adapters.companion）：{type(error).__name__}"
            return
        self._context_source = DiaryContextSource(plugin)
        self._tool_source = DiaryToolSource(plugin)
        try:
            app = await create_application(
                context=plugin.context,
                data_root=plugin.companion_data_root(),
                config=config,
                context_source=self._context_source,
                tool_source=self._tool_source,
                grant_checker=self.check_device_grant,
                scope_resolver=self.resolve_event_scope,
            )
        except Exception as error:  # noqa: BLE001
            self.state = "unavailable"
            self.reason = f"陪伴内核初始化失败：{type(error).__name__}"
            return
        self._app = app
        self.state = "ready"
        self.reason = ""

    async def configure(self) -> None:
        """设置保存后的热应用；未就绪时尝试启动。"""
        if not self.active:
            await self.start()
            return
        config = kernel_config_of(self._plugin._host_settings.companion)
        problems = validate_kernel_config(config)
        if problems:
            self.reason = "；".join(problems)
            return
        try:
            await self._app.configure(config)
            self.reason = ""
        except Exception as error:  # noqa: BLE001 - 热应用失败保持旧配置生效
            self.reason = f"内核配置热应用失败：{type(error).__name__}"

    async def close(self) -> None:
        app, self._app = self._app, None
        if app is not None:
            try:
                await app.close()
            except Exception:  # noqa: BLE001 - 卸载路径不能被内核关闭卡死
                pass
        self.state = "uninitialized"
        self.reason = "尚未启动"

    # ---- 事件转发 ------------------------------------------------------------

    async def resolve_event_scope(self, event) -> str:
        """事件 → 本实例的 scope 钥匙（面板/角色/设备/QQ 共用同一把）。

        - 隔离开启 → 平台实例 ID（每个实例一把钥匙）；
        - 隔离关闭（默认单实例）→ legacy 桶的登记名（**面板也用这把**，
          所以默认配置下 QQ 也能接管面板创建的角色）；
        - 归属不可用 → 空串（调用方必须拒绝接管，不回落公共实例）。
        """
        manager = getattr(self._plugin, "_manager", None)
        if manager is None:
            return ""
        try:
            runtime = manager.resolve_event(event)
        except Exception:  # noqa: BLE001 - 归属解析失败按"不明"处理
            return ""
        if runtime is None:
            return ""
        return str(getattr(runtime, "scope", "") or "")

    async def relay_event(self, event):
        """把事件交给内核 ``qq.handle_event``；未就绪时静默交还宿主（不接管）。"""
        if not self.active:
            return
        async for result in self._app.qq.handle_event(event):
            yield result

    # ---- v3 设备回调（身份由服务端绑定构造） -----------------------------------

    async def v3_authenticate(self, credential: str):
        host = self._plugin._host_settings
        if not host.enabled or not bool(host.pet_bridge.get("enabled")):
            return None
        binding = self._devices.authenticate(credential)
        if binding is None:
            return None
        if not await self._binding_active(binding):
            raise PermissionError("Device binding is no longer active")
        return binding

    async def check_device_grant(self, actor, turn_id: str, grant: dict) -> None:
        """**在途回合的设备授权复核**（内核在执行前/派发前/提交前各调一次）。

        设备被撤销（或绑定失效）后，关联回合必须终止：不再派发写工具、
        不写入新历史、不返回可采纳的 completed。已经发生的外部副作用
        按账本收敛（uncertain），**不自动重放**。

        判定包含两层，缺一不可：
        1. **绑定仍然有效**（台账里还有这台设备，且实例/角色/主体三项对得上）；
        2. **聊天许可仍然成立**——与 QQ 走同一个 ``allows_chat`` 判定，
           设备凭据不能替"名单外的主体"拿到聊天权。

        非设备回合（QQ）没有 grant，直接放行——不误伤无关回合。
        """
        if not grant or grant.get("kind") != "device":
            return
        device_id = str(grant.get("device_id") or "")
        if not device_id:
            raise companion_errors.forbidden("设备绑定缺失，本回合终止")
        scope_id = str(grant.get("scope_id") or "")
        subject_id = str(grant.get("subject_id") or "")
        binding = {
            "device_id": device_id,
            "scope_id": scope_id,
            "character_id": str(grant.get("character_id") or ""),
            "subject_id": subject_id,
        }
        if not await self._binding_active(binding):
            raise companion_errors.forbidden("设备绑定已撤销，本回合终止")
        if not await self._chat_allowed(scope_id, subject_id):
            raise companion_errors.forbidden("该主体不在本实例的聊天许可名单内，本回合终止")

    async def _chat_allowed(self, scope_id: str, subject_id: str) -> bool:
        """聊天许可判定：与 QQ **同一个**服务端判定（``AccessPolicy``）。

        内核未就绪时按"暂不判定"放行——真正的拒绝发生在建 Actor 时
        （``ActorService.for_subject``），那里才是统一的入口。
        """
        app = self._app
        if app is None:
            return True
        try:
            return bool(await app.access.allows_chat(scope_id, subject_id))
        except Exception:  # noqa: BLE001 - 判定读不到时不误杀在途回合
            logger.warning("[companion] 聊天许可判定失败，按放行处理: %s/%s", scope_id, subject_id)
            return True

    async def _binding_active(self, binding: dict) -> bool:
        host = self._plugin._host_settings
        if not host.enabled or not bool(host.pet_bridge.get("enabled")):
            return False
        # 绑定必须与台账记录一致（防任何环节传入手改 dict）：scope/角色/主体三项都对上，
        # 哪一项不符一律按失效处理——设备凭据只代表它签发时被绑定的那一个身份。
        try:
            record = next(
                (item for item in self._devices.list_devices() if item.get("device_id") == binding.get("device_id")),
                None,
            )
        except Exception:  # noqa: BLE001 - 台账不可读按失效处理
            return False
        if record is None or any(
            str(record.get(key) or "") != str(binding.get(key) or "")
            for key in ("scope_id", "character_id", "subject_id")
        ):
            return False
        runtime = self._plugin._manager.resolve(str(binding.get("scope_id") or ""))
        if runtime is None or str(binding.get("subject_id") or "") not in set(runtime.settings.love_peers):
            return False
        if not self.active:
            return True  # 凭据有效即可重连；聊天在请求时以 unavailable 明确拒绝
        try:
            role = await self._app.roles.get(binding["scope_id"], binding["character_id"])
        except Exception:  # noqa: BLE001 - 角色查询失败按绑定失效处理
            return False
        return bool(field_of(role, "enabled"))

    async def _actor_for_binding(self, binding: dict) -> dict:
        app = self.require_app()
        scope = str(binding.get("scope_id") or "")
        subject = str(binding.get("subject_id") or "")
        character = str(binding.get("character_id") or "")
        runtime = self._plugin._manager.resolve(scope)
        if runtime is None:
            raise V3BusinessError("not_found")
        if subject not in set(runtime.settings.love_peers):
            raise V3BusinessError("forbidden")
        try:
            # Actor 保持内核原样（对象或 dict）：后续要传回 chat.* 的就是它。
            return await app.actors.for_subject(
                scope, character, subject, channel="device", conversation_kind="private"
            )
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            raise V3BusinessError(code or "forbidden") from error

    async def v3_capabilities(self, binding: dict) -> dict:
        app = self.require_app()
        actor = await self._actor_for_binding(binding)
        try:
            caps = await app.chat.capabilities(actor)
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            raise V3BusinessError(code or "unavailable") from error
        caps = record_to_dict(caps) or {}
        return {
            "ok": True,
            "agent_id": str(self._plugin._host_settings.pet_bridge.get("agent_id") or ""),
            "character_id": str(field_of(actor, "character_id") or ""),
            "scope_id": str(field_of(actor, "scope_id") or ""),
            "capabilities": {
                "chat": bool(caps.get("chat", True)),
                "turn_query": bool(caps.get("turn_query", True)),
                "state": self._state_ready(binding),
                "voice": bool(caps.get("voice", False)),
                "streaming": bool(caps.get("streaming", False)),
                "media": bool(caps.get("media", False)),
            },
        }

    async def v3_chat(self, binding: dict, request_id: str, text: str) -> dict:
        app = self.require_app()
        actor = await self._actor_for_binding(binding)
        # 回合与**设备绑定**关联：撤销后在途回合立即终止（写工具不再派发、
        # 不写新历史、不返回 completed）。
        grant = {
            "kind": "device",
            "device_id": str(binding.get("device_id") or ""),
            "scope_id": str(binding.get("scope_id") or ""),
            "character_id": str(binding.get("character_id") or ""),
            "subject_id": str(binding.get("subject_id") or ""),
        }
        try:
            return self._turn_projection(
                await app.chat.execute(actor, request_id, text, grant=grant)
            )
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            if code:
                raise V3BusinessError(code) from error
            raise

    async def v3_cancel(self, binding: dict, request_id: str) -> dict:
        """设备侧主动撤销本回合（协议 DELETE /api/pet/v3/turns/{request_id}）。"""
        app = self.require_app()
        actor = await self._actor_for_binding(binding)
        try:
            found = await app.chat.cancel(actor, request_id)
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            if code:
                raise V3BusinessError(code) from error
            raise
        if found is None:
            raise V3BusinessError("not_found")
        return self._turn_projection(found)

    async def v3_query(self, binding: dict, request_id: str):
        app = self.require_app()
        actor = await self._actor_for_binding(binding)
        try:
            found = await app.chat.get_turn(actor, request_id)
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            if code:
                raise V3BusinessError(code) from error
            raise
        return self._turn_projection(found)

    def _turn_projection(self, result):
        """TurnResult（dict 或 dataclass）→ 协议 dict；validation 投影为短文本。"""
        record = record_to_dict(result)
        if record is None:
            return None
        record["validation"] = validation_text(record.get("validation"))
        return record

    def _state_ready(self, binding: dict) -> bool:
        runtime = self._plugin._manager.resolve(str(binding.get("scope_id") or ""))
        return runtime is not None and str(binding.get("subject_id") or "") in set(runtime.settings.love_peers)

    async def v3_state(self, binding: dict) -> dict:
        app = self.require_app()
        actor = await self._actor_for_binding(binding)
        host = self._plugin._host_settings
        shim = {
            "device_id": str(binding.get("device_id") or ""),
            # build_snapshot 要求 agent 与 configured 匹配、principal 在获准名单内——
            # 这两条正是 v3 的服务端策略，用 v1 形状的绑定复用同一投影。
            "agent_id": str(host.pet_bridge.get("agent_id") or ""),
            "principal_id": str(field_of(actor, "subject_id") or ""),
        }
        runtime = self._plugin._manager.resolve(str(field_of(actor, "scope_id") or ""))
        if runtime is None:
            raise V3BusinessError("not_found")
        with self._plugin._bind_runtime(runtime):
            snapshot = build_snapshot(
                runtime.life, runtime.state, runtime.settings, shim, self._plugin._now()
            )
        snapshot["schema_version"] = 3
        return snapshot

    # ---- 主动消息经内核 -------------------------------------------------------

    def default_character(self, runtime) -> str:
        mapping = self._plugin._host_settings.companion.get("default_characters") or {}
        value = mapping.get(runtime.scope) if isinstance(mapping, dict) else ""
        return str(value or "")

    def _runtime_for_umo(self, umo: str):
        manager = self._plugin._manager
        if manager.isolation_on:
            return manager.resolve(runtime_mod.scope_id_from_umo(umo))
        return manager.legacy_runtime

    async def deliver_proactive(self, umo: str, trigger_text: str) -> tuple[bool, str]:
        """内核就绪时用她本人（新角色）生成并直发主动消息。

        返回 ``(delivered, reason)``：``delivered`` 只在宿主确认真正发出时为 True；
        生成成功不等于投递成功。内核不可用、角色未指定或执行失败都以明确 reason
        拒绝（调用方记录诊断），**不**退回固定答复或旧核心。
        """
        plugin = self._plugin
        if not self.active:
            return False, "陪伴聊天内核未就绪"
        runtime = self._runtime_for_umo(umo)
        if runtime is None:
            return False, "会话没有可用的实例归属"
        character_id = self.default_character(runtime)
        if not character_id:
            return False, "该实例没有配置默认角色（companion.default_characters）"
        session = Session.from_umo(umo)
        subject = session.person_id()
        if not subject:
            return False, "会话没有可识别的对话主体"
        kind = "group" if session.is_group else "private"
        group_id = (session.group_id or session.session_id) if kind == "group" else None
        try:
            actor = await self._app.actors.for_subject(
                runtime.scope, character_id, subject,
                channel="qq", conversation_kind=kind,
                group_id=group_id,
            )
            request_id = "proactive_" + uuid.uuid4().hex[:24]
            raw = await self._app.chat.execute(actor, request_id, trigger_text)
            result = record_to_dict(raw) or {}
        except Exception as error:  # noqa: BLE001
            code = error_code_of(error)
            return False, f"内核生成失败（{code or type(error).__name__}）"
        if result.get("status") != "completed":
            return False, f"回合未完成（status={result.get('status')}）"
        reply = str(result.get("validated_reply") or "")
        if not reply:
            return False, "回合没有可展示的回复"
        sent = await plugin.send_plain_text(umo, reply)
        if sent is not True:
            return False, "平台未确认发送成功"
        return True, reply


__all__ = [
    "CompanionWiring",
    "KERNEL_CODES",
    "error_code_of",
    "kernel_config_of",
    "validate_kernel_config",
]
