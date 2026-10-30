"""Agent 运行器协议：core 只认这份签名，宿主实现（tool_loop_agent）在 adapters 层。

``run_turn`` 的职责（契约三）：
- 真正执行「调用获准工具的循环」——宿主 SDK（``tool_loop_agent``）或测试替身，
  core 不自己摆弄 provider；
- 工具每次派发/返回都通过 ``observer`` 通知 core（turn_id/call_id 关联），
  observer 抛出 :class:`CompanionError` 时必须中止循环并返回 ``aborted``；
- ``allow_tools=False`` 用于预算内的修正调用（纯文本生成，不给工具）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .types import Actor

if TYPE_CHECKING:  # pragma: no cover
    from .errors import CompanionError


@dataclass
class ToolEvent:
    call_id: str
    name: str
    write: bool
    outcome: str | None = None  # "done" / None=结局不明
    error: str | None = None


@dataclass
class AgentRunResult:
    text: str
    tool_events: list[ToolEvent] = field(default_factory=list)
    aborted: bool = False
    """observer 拒绝（撤销/角色变更）导致的中止——不是模型错误。"""
    error: str | None = None


@runtime_checkable
class TurnObserver(Protocol):
    async def on_tool_event(
        self, turn_id: str, event: ToolEvent, *, phase: str
    ) -> None:
        """phase: "dispatch"（执行前，可抛 CompanionError 拒绝）|"result"（返回后）。"""
        ...


@runtime_checkable
class AgentRunner(Protocol):
    async def run_turn(
        self,
        *,
        actor: Actor,
        turn_id: str,
        channel: str,
        system_prompt: str,
        prompt: str,
        contexts: list[dict],
        max_steps: int,
        observer: TurnObserver,
        allow_tools: bool = True,
    ) -> AgentRunResult:
        """执行一轮 agent（带或不带工具）。失败抛异常或返回带 error 的结果。"""
        ...

    async def tool_names(self, actor: Actor) -> list[str]:
        """该 Actor 当前可用的工具名（capabilities 用；不可用返回空表）。"""
        ...
