"""身份解析：实例（scope）/角色/主体/会话类型 → Actor 与 conversation_id。

核心规则（《并行接口约定》三）：
- ``for_subject`` 是服务端内部方法。B 必须先经 Dashboard 权限/设备绑定校验，
  QQ 身份由 QQ 适配器从平台事件解析；调用方不能自报权限。
- 同一 scope+character+subject 的私聊在 QQ 与设备解析到**同一个**
  conversation_id（不含 channel）；群聊独立且带 group_id，不与私聊合并。
- 角色不存在 / 禁用 → 在这里明确拒绝，绝不回落公共实例。
- 权限名单（chat_roster）与亲密对象名单（intimate）分开建模；
  亲密对象不等于管理员，管理员也不自动获得亲密可见资格。
"""

from __future__ import annotations

from typing import Awaitable, Callable

from . import errors
from .actors_policy import AccessPolicy
from .types import Actor, Role

RoleLookup = Callable[[str, str], Awaitable[Role | None]]


class ActorService:
    def __init__(self, data_root, role_lookup: RoleLookup) -> None:
        self._role_lookup = role_lookup
        self._policy = AccessPolicy(data_root / "access")

    @property
    def policy(self) -> AccessPolicy:
        """权限/亲密名单管理（B 的 Dashboard 可经 Application 暴露它）。"""
        return self._policy

    async def for_subject(
        self,
        scope_id: str,
        character_id: str,
        subject_id: str,
        *,
        channel: str,
        conversation_kind: str = "private",
        group_id: str | None = None,
    ) -> Actor:
        if not scope_id or not character_id or not subject_id:
            raise errors.invalid_request("实例、角色或主体缺失，拒绝解析身份")
        if channel not in ("qq", "device"):
            raise errors.invalid_request(f"未知渠道: {channel!r}")
        if conversation_kind not in ("private", "group"):
            raise errors.invalid_request(f"未知会话类型: {conversation_kind!r}")
        if conversation_kind == "group":
            if not group_id:
                raise errors.invalid_request("群聊会话必须提供 group_id")
        else:
            group_id = None

        role = await self._role_lookup(scope_id, character_id)
        if role is None:
            raise errors.not_found("该实例下没有这个角色")
        if not role.enabled:
            raise errors.forbidden("角色已禁用，暂停新回合")

        if not await self._policy.allows_chat(scope_id, subject_id):
            raise errors.forbidden("该主体不在本实例的许可名单内")

        permissions = ["chat"]
        if await self._policy.is_intimate(scope_id, subject_id):
            permissions.append("intimate")

        conversation_id = build_conversation_id(
            scope_id=scope_id,
            character_id=character_id,
            conversation_kind=conversation_kind,
            subject_id=subject_id,
            group_id=group_id,
        )
        return Actor(
            scope_id=scope_id,
            character_id=character_id,
            subject_id=subject_id,
            conversation_id=conversation_id,
            conversation_kind=conversation_kind,
            group_id=group_id,
            channel=channel,
            permissions=tuple(permissions),
        )


def build_conversation_id(
    *,
    scope_id: str,
    character_id: str,
    conversation_kind: str,
    subject_id: str,
    group_id: str | None,
) -> str:
    """确定性逻辑会话 id。私聊不含 channel —— QQ/PC 天然共享同一会话。"""
    if conversation_kind == "group":
        return f"{scope_id}|{character_id}|group|{group_id}"
    return f"{scope_id}|{character_id}|private|{subject_id}"
