"""陪伴内核的公共类型。

冻结字段以《并行接口约定》为准，额外字段允许扩展但必需字段不能缺失。
记录与结果对 B 以普通 dict 交付（``to_dict()``），内部传递用 dataclass。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# TurnResult.status 只用这五个；"cancelled" 不是合法状态，撤销/角色切换
# 收敛为 failed + error_code（"cancelled"/"role_changed"/"revoked"）。
TURN_STATUSES = ("accepted", "running", "completed", "failed", "uncertain")

CHANNELS = ("qq", "device")
CONVERSATION_KINDS = ("private", "group")

MEMORY_VISIBILITIES = ("subject", "character")
MEMORY_SOURCES = ("model", "user", "system")


@dataclass
class Role:
    """一个可聊天的角色定义。``character_id`` 是稳定身份，改名不改 id。"""

    scope_id: str
    character_id: str
    display_name: str
    persona_text: str
    style_text: str
    relationship_boundaries: str
    enabled: bool
    revision: int
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "scope_id": self.scope_id,
            "character_id": self.character_id,
            "display_name": self.display_name,
            "persona_text": self.persona_text,
            "style_text": self.style_text,
            "relationship_boundaries": self.relationship_boundaries,
            "enabled": self.enabled,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(data: dict) -> "Role":
        return Role(
            scope_id=str(data.get("scope_id", "")),
            character_id=str(data.get("character_id", "")),
            display_name=str(data.get("display_name", "")),
            persona_text=str(data.get("persona_text", "")),
            style_text=str(data.get("style_text", "")),
            relationship_boundaries=str(data.get("relationship_boundaries", "")),
            enabled=bool(data.get("enabled", True)),
            revision=int(data.get("revision", 1)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass(frozen=True)
class Actor:
    """一轮对话的身份：归属全部由服务端解析，不接受调用方自报。"""

    scope_id: str
    character_id: str
    subject_id: str
    conversation_id: str
    conversation_kind: str
    group_id: str | None
    channel: str
    permissions: tuple[str, ...] = field(default=())

    def to_dict(self) -> dict:
        return {
            "scope_id": self.scope_id,
            "character_id": self.character_id,
            "subject_id": self.subject_id,
            "conversation_id": self.conversation_id,
            "conversation_kind": self.conversation_kind,
            "group_id": self.group_id,
            "channel": self.channel,
            "permissions": list(self.permissions),
        }


@dataclass
class Memory:
    """一条人物事实/偏好。归属（scope/character/subject）由 Actor 决定。"""

    memory_id: str
    scope_id: str
    character_id: str
    subject_id: str
    text: str
    source: str
    visibility: str
    revision: int
    archived: bool
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self, include_owner: bool = True) -> dict:
        data = {
            "memory_id": self.memory_id,
            "text": self.text,
            "source": self.source,
            "visibility": self.visibility,
            "revision": self.revision,
            "archived": self.archived,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if include_owner:
            data["scope_id"] = self.scope_id
            data["character_id"] = self.character_id
            data["subject_id"] = self.subject_id
        return data

    @staticmethod
    def from_dict(data: dict) -> "Memory":
        return Memory(
            memory_id=str(data.get("memory_id", "")),
            scope_id=str(data.get("scope_id", "")),
            character_id=str(data.get("character_id", "")),
            subject_id=str(data.get("subject_id", "")),
            text=str(data.get("text", "")),
            source=str(data.get("source", "")),
            visibility=str(data.get("visibility", "subject")),
            revision=int(data.get("revision", 1)),
            archived=bool(data.get("archived", False)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class TurnResult:
    """一轮对话的对外结果。未完成时 ``validated_reply`` 为空字符串。"""

    request_id: str
    turn_id: str
    status: str
    character_id: str
    conversation_id: str
    validated_reply: str
    validation: dict
    degraded: bool
    error_code: str | None = None
    channel: str = ""
    scope_id: str = ""
    subject_id: str = ""
    tool_calls: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in TURN_STATUSES:
            raise ValueError(f"invalid turn status: {self.status!r}")

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "turn_id": self.turn_id,
            "status": self.status,
            "character_id": self.character_id,
            "conversation_id": self.conversation_id,
            "validated_reply": self.validated_reply,
            "validation": dict(self.validation),
            "degraded": bool(self.degraded),
            "error_code": self.error_code,
            "channel": self.channel,
            "scope_id": self.scope_id,
            "subject_id": self.subject_id,
            "tool_calls": [dict(item) for item in self.tool_calls],
        }

    @staticmethod
    def from_dict(data: dict) -> "TurnResult":
        return TurnResult(
            request_id=str(data.get("request_id", "")),
            turn_id=str(data.get("turn_id", "")),
            status=str(data.get("status", "failed")),
            character_id=str(data.get("character_id", "")),
            conversation_id=str(data.get("conversation_id", "")),
            validated_reply=str(data.get("validated_reply", "")),
            validation=dict(data.get("validation") or {}),
            degraded=bool(data.get("degraded", False)),
            error_code=data.get("error_code"),
            channel=str(data.get("channel", "")),
            scope_id=str(data.get("scope_id", "")),
            subject_id=str(data.get("subject_id", "")),
            tool_calls=list(data.get("tool_calls") or []),
        )
