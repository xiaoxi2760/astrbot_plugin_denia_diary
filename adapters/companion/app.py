"""CompanionApplication：B 直接持有的应用对象。

``create_application``（bootstrap.py）构造并返回本对象；B 保存设置后调用
``await app.configure(new_config)`` 热应用，关闭时 ``await app.close()``。

暴露面：
- ``roles`` / ``actors`` / ``memories`` / ``chat`` / ``qq`` —— 契约五对象；
- ``access`` —— 权限名单与亲密名单管理（Dashboard 接线用，A 的扩展）；
- ``current_config()`` —— 当前内核配置快照（活跃回合已各自冻结）。
"""

from __future__ import annotations

import asyncio

try:  # 双分支同 web_api 约定
    from ...core._log import logger
    from ...core.companion import errors
    from ...core.companion.actors import ActorService
    from ...core.companion.chat import ChatService
    from ...core.companion.config import KernelConfig, normalize_config
    from ...core.companion.memories import MemoryService
    from ...core.companion.roles import RoleService
    from ...core.companion.turnstore import TurnLedger
    from ...core.runtime import scope_id_from_event
except ImportError:  # pragma: no cover
    from core._log import logger
    from core.companion import errors
    from core.companion.actors import ActorService
    from core.companion.chat import ChatService
    from core.companion.config import KernelConfig, normalize_config
    from core.companion.memories import MemoryService
    from core.companion.roles import RoleService
    from core.companion.turnstore import TurnLedger
    from core.runtime import scope_id_from_event

from .qq import CompanionQQ


class CompanionApplication:
    def __init__(
        self,
        *,
        data_root,
        roles: RoleService,
        actors: ActorService,
        memories: MemoryService,
        chat: ChatService,
        ledger: TurnLedger,
        history,
        runner,
        context_source=None,
        tool_source=None,
        scope_resolver=None,
    ) -> None:
        self._data_root = data_root
        self.roles = roles
        self.actors = actors
        self.memories = memories
        self.chat = chat
        self._ledger = ledger
        self._history = history
        self._runner = runner
        self._context_source = context_source
        self._tool_source = tool_source
        # 实例归属解析器（**注入式**，B 侧提供）：把事件映射到"面板/角色/设备
        # 用的那把 scope 钥匙"。内核独立运行时为空 → 用平台实例 ID（见 qq.py）。
        self._scope_resolver = scope_resolver
        self._config = KernelConfig()
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._startup_recovered = 0
        self.qq = CompanionQQ(self)

    # -- 实例归属 -------------------------------------------------------------

    async def resolve_scope(self, event) -> str:
        """事件 → 本实例的 scope 钥匙（空串＝归属不明，调用方必须拒绝接管）。

        宿主注入了解析器时**以宿主为准**：面板、角色、设备绑定、QQ 用的是同一把
        钥匙（单实例模式下是 legacy 桶，多实例模式下是平台实例 ID）。
        没有注入（内核独立使用）→ 回落到平台实例 ID。
        """
        resolver = self._scope_resolver
        if resolver is not None:
            try:
                scope = await resolver(event)
            except Exception as error:  # noqa: BLE001 - 解析失败按"归属不明"处理
                logger.warning("[companion] 实例归属解析失败，本轮拒绝接管: %s", error)
                return ""
            text = str(scope or "").strip()
            return text
        return scope_id_from_event(event)

    # -- 配置 ---------------------------------------------------------------

    def current_config(self) -> KernelConfig:
        return self._config

    async def configure(self, config: dict | None) -> None:
        """B 保存设置后热应用。活跃回合开始时已冻结配置，不受影响。"""
        self._config = normalize_config(config)
        logger.info(
            "[companion] 配置已应用: enabled=%s provider_id=%r default_characters=%s",
            self._config.enabled,
            self._config.provider_id,
            self._config.default_characters,
        )

    # -- 生命周期 -------------------------------------------------------------

    def _closing_flag(self) -> bool:
        return self._closing

    async def close(self) -> None:
        """停收新回合；已运行回合在各自的收敛点正常落账。"""
        async with self._close_lock:
            self._closing = True
        logger.info("[companion] 应用已关闭（不再接受新回合）")

    # -- A 的扩展：权限名单管理（Dashboard 接线用） ------------------------------

    @property
    def access(self):
        return self.actors.policy

    # -- 诊断 -----------------------------------------------------------------

    async def recover_pending(self) -> int:
        """重启后调用：把账本中 accepted/running 的旧回合收敛为 uncertain。

        bootstrap 启动时已自动执行一次（计数在 :attr:`startup_recovered`）；
        重复调用幂等。
        """
        return await self._ledger.load_and_recover()

    @property
    def startup_recovered(self) -> int:
        return self._startup_recovered

    def set_startup_recovered(self, count: int) -> None:
        self._startup_recovered = count

    # -- 供测试/诊断用 ---------------------------------------------------------

    @property
    def ledger(self) -> TurnLedger:
        return self._ledger
