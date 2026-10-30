"""陪伴内核的装配工厂（契约二的固定入口）。

用法（B 的 main.py）::

    from adapters.companion.bootstrap import create_application

    app = await create_application(
        context=self.context,          # 真实 AstrBot Context
        data_root=...,                 # B 分配的专用空数据根
        config={"enabled": True, "provider_id": "", "default_characters": {...}, ...},
        context_source=...,            # 可选：B 的日记/生活上下文
        tool_source=...,               # 可选：B 的获准工具（返回 AstrBot ToolSet）
    )

没有 context_source/tool_source 时内核仍完整可用（纯聊天 + 内置记忆工具），
这不是旧后端回退。
"""

from __future__ import annotations

from pathlib import Path

from . import _shim
from ._shim import ASTRBOT_AVAILABLE

try:  # 双分支同 web_api 约定
    from ...core._log import logger
    from ...core.companion.actors import ActorService
    from ...core.companion.chat import ChatService
    from ...core.companion.history import InMemoryHistoryStore
    from ...core.companion.memories import MemoryService
    from ...core.companion.roles import RoleService
    from ...core.companion.turnstore import TurnLedger
except ImportError:  # pragma: no cover
    from core._log import logger
    from core.companion.actors import ActorService
    from core.companion.chat import ChatService
    from core.companion.history import InMemoryHistoryStore
    from core.companion.memories import MemoryService
    from core.companion.roles import RoleService
    from core.companion.turnstore import TurnLedger

from .app import CompanionApplication
from .errors import CompanionError  # noqa: F401  (契约要求本包导出)
from .hosthistory import HostHistoryStore, wire_persona_sink


async def create_application(
    *,
    context,
    data_root,
    config: dict | None,
    context_source=None,
    tool_source=None,
    runner=None,
    grant_checker=None,
    scope_resolver=None,
) -> CompanionApplication:
    """装配并启动陪伴内核。``context`` 为真实 AstrBot Context。

    缺宿主（离线/测试）时 ``context`` 可以传 ``None``：历史退化为内存实现、
    不做宿主人设同步。``runner`` 允许注入替代 AgentRunner（A 的离线测试与
    B 的早期联调用；生产路径永远走宿主 tool_loop_agent 实现）。
    ``grant_checker`` 是**外部授权复核**（B 侧设备绑定有效性）：内核在
    执行前、每次写工具派发前、提交前各调一次，撤销后使在途回合终止。
    ``scope_resolver`` 是**实例归属解析**（B 侧提供）：把事件映射到面板/角色/
    设备用的那把 scope 钥匙；不给则内核用平台实例 ID。
    """
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)

    ledger = TurnLedger(root)
    roles = RoleService(root)
    memories = MemoryService(root)

    if context is not None and ASTRBOT_AVAILABLE:
        history = HostHistoryStore(context)
        wire_persona_sink(roles, context)
    else:
        logger.warning(
            "[companion] 无宿主 context，历史使用内存实现（仅测试/演示，勿用于生产）"
        )
        history = InMemoryHistoryStore()

    def _role_lookup(scope_id: str, character_id: str):
        return roles.get(scope_id, character_id)

    actors = ActorService(root, role_lookup=_role_lookup)
    memories.bind_role_lookup(_role_lookup)

    app = CompanionApplication(
        data_root=root,
        roles=roles,
        actors=actors,
        memories=memories,
        chat=None,  # 下面先构造 runner 再补 chat（相互引用）
        ledger=ledger,
        history=history,
        runner=runner,
        context_source=context_source,
        tool_source=tool_source,
        scope_resolver=scope_resolver,
    )

    if runner is None:
        runner = _build_runner(
            context=context,
            tool_source=tool_source,
            memories=memories,
            chat_holder=app,
            config_getter=app.current_config,
        )
    elif hasattr(runner, "bind_memories"):
        runner.bind_memories(memories)

    chat = ChatService(
        roles=roles,
        memories=memories,
        history=history,
        ledger=ledger,
        runner=runner,
        config_getter=app.current_config,
        context_source=context_source,
        closing_flag=app._closing_flag,
        grant_checker=grant_checker,
    )

    # ChatService 需要在 ensure_turn_active 里用 guard；runner 的记忆工具
    # 反向通过 chat.ensure_turn_active 复核授权。
    app.chat = chat
    app._runner = runner
    if hasattr(runner, "bind_ensure_active"):
        runner.bind_ensure_active(chat.ensure_turn_active)

    await app.configure(config)
    recovered = await app.recover_pending()
    app.set_startup_recovered(recovered)
    if recovered:
        logger.info(f"[companion] 重启收敛：{recovered} 个未完成回合标记为 uncertain")
    return app


def _build_runner(*, context, tool_source, memories, chat_holder, config_getter):
    from .hostbridge import HostAgentRunner

    # ensure_active 在 chat 构造完成后回填（bind_ensure_active）；
    # 记忆工具按轮构建，回填先于任何真实回合。
    return HostAgentRunner(
        context=context,
        tool_source=tool_source,
        memories=memories,
        ensure_active=None,
        config_getter=config_getter,
    )
