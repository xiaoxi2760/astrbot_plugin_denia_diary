"""FakeCompanionApplication：任务一 A 内核的**测试替身**（并行开发用）。

精确遵守《并行接口约定》v1 的固定工厂与公共方法：

- ``create_application(*, context, data_root, config, context_source=None, tool_source=None)``
- 返回对象拥有 ``roles`` / ``actors`` / ``memories`` / ``chat`` / ``qq`` 与异步
  ``configure(config)`` / ``close()``
- 错误带 ``code``（``invalid_request/not_found/forbidden/conflict/unavailable/uncertain``）

**只用于测试**：B 用它并行验证接线、页面、HTTP 与日记桥；生产路径绝不 import
本模块（生产必须调用 ``adapters.companion.bootstrap.create_application``，内核缺失时
明确拒绝新聊天）。状态在内存里，不落盘——持久边界是 A 的职责，这里只为测试服务。
"""
from __future__ import annotations

import itertools
import re
import uuid

ERROR_CODES = ("invalid_request", "not_found", "forbidden", "conflict", "unavailable", "uncertain")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
TURN_EXTRA_KEY = "denia_companion_turn_id"


class CompanionFakeError(Exception):
    """契约错误形状的最小替身：``code`` + 不含私密内容的 message。"""

    def __init__(self, code: str, message: str = "") -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown error code: {code}")
        super().__init__(message or code)
        self.code = code


def _text(value, field: str = "value", maximum: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise CompanionFakeError("invalid_request", f"{field} must be text of 1..{maximum} chars")
    return value


def create_application(*, context, data_root, config, context_source=None, tool_source=None):
    """契约工厂（异步）。``data_root`` 只被记录，不读写。"""
    return _create(config=config, context_source=context_source, tool_source=tool_source,
                   context=context, data_root=data_root)


async def _create(*, config, context_source, tool_source, context, data_root):
    app = FakeCompanionApplication(
        context=context, data_root=data_root,
        context_source=context_source, tool_source=tool_source,
    )
    await app.configure(config or {})
    return app


class FakeRole(dict):
    @property
    def character_id(self):
        return self["character_id"]


class FakeMemory(dict):
    pass


class FakeRoles:
    def __init__(self, app) -> None:
        self._app = app

    async def create(self, scope_id, definition):
        scope_id = _text(scope_id, "scope_id")
        if not isinstance(definition, dict):
            raise CompanionFakeError("invalid_request", "definition must be an object")
        display_name = _text(definition.get("display_name") or definition.get("name"), "display_name", 128)
        character_id = "char_" + uuid.uuid4().hex[:12]
        role = FakeRole({
            "scope_id": scope_id,
            "character_id": character_id,
            "display_name": display_name,
            "persona_text": str(definition.get("persona_text") or ""),
            "style_text": str(definition.get("style_text") or ""),
            "relationship_boundaries": str(definition.get("relationship_boundaries") or ""),
            "enabled": True,
            "revision": 1,
        })
        self._app._roles[(scope_id, character_id)] = role
        return dict(role)

    async def list(self, scope_id):
        scope_id = _text(scope_id, "scope_id")
        return [dict(role) for (scope, _), role in sorted(self._app._roles.items()) if scope == scope_id]

    async def get(self, scope_id, character_id):
        role = self._app._roles.get((_text(scope_id, "scope_id"), _text(character_id, "character_id")))
        return dict(role) if role is not None else None

    async def update(self, scope_id, character_id, changes, expected_revision):
        key = (_text(scope_id, "scope_id"), _text(character_id, "character_id"))
        role = self._app._roles.get(key)
        if role is None:
            raise CompanionFakeError("not_found", "character not found")
        if not isinstance(changes, dict):
            raise CompanionFakeError("invalid_request", "changes must be an object")
        if expected_revision != role["revision"]:
            raise CompanionFakeError("conflict", "revision conflict")
        allowed = {"display_name", "persona_text", "style_text", "relationship_boundaries", "enabled"}
        unknown = set(changes) - allowed
        if unknown:
            raise CompanionFakeError("invalid_request", f"unknown fields: {sorted(unknown)}")
        if "display_name" in changes:
            role["display_name"] = _text(changes["display_name"], "display_name", 128)
        for field in ("persona_text", "style_text", "relationship_boundaries"):
            if field in changes:
                role[field] = str(changes[field] or "")
        if "enabled" in changes:
            if not isinstance(changes["enabled"], bool):
                raise CompanionFakeError("invalid_request", "enabled must be a boolean")
            role["enabled"] = changes["enabled"]
        role["revision"] += 1
        return dict(role)


class FakeActors:
    def __init__(self, app) -> None:
        self._app = app

    async def for_subject(self, scope_id, character_id, subject_id, *, channel,
                          conversation_kind="private", group_id=None):
        scope_id = _text(scope_id, "scope_id")
        character_id = _text(character_id, "character_id")
        subject_id = _text(subject_id, "subject_id")
        if channel not in {"qq", "device"}:
            raise CompanionFakeError("invalid_request", "channel must be qq or device")
        if conversation_kind not in {"private", "group"}:
            raise CompanionFakeError("invalid_request", "conversation_kind must be private or group")
        role = self._app._roles.get((scope_id, character_id))
        if role is None:
            raise CompanionFakeError("not_found", "character not found")
        if not role["enabled"]:
            raise CompanionFakeError("forbidden", "character is disabled")
        if not subject_id:
            raise CompanionFakeError("invalid_request", "subject is required")
        if conversation_kind == "group":
            if not _text(group_id, "group_id"):
                raise CompanionFakeError("invalid_request", "group_id is required for group")
            conversation_id = f"conv:{scope_id}:{character_id}:group:{group_id}"
        else:
            # 同一获准实例/角色/主体的私聊：QQ 与设备解析到同一逻辑会话。
            conversation_id = f"conv:{scope_id}:{character_id}:private:{subject_id}"
        return {
            "scope_id": scope_id,
            "character_id": character_id,
            "subject_id": subject_id,
            "conversation_id": conversation_id,
            "conversation_kind": conversation_kind,
            "group_id": _text(group_id, "group_id") if group_id else "",
            "channel": channel,
            "permissions": ["chat", "memory", "diary"],
        }


class FakeMemories:
    def __init__(self, app) -> None:
        self._app = app
        self._ids = itertools.count(1)

    def _owned(self, actor):
        key = (actor["scope_id"], actor["character_id"], actor["subject_id"])
        return self._app._memories.setdefault(key, {})

    async def search(self, actor, query, limit=20):
        records = self._owned(actor)
        text = str(query or "")
        found = [
            dict(record) for record in records.values()
            if not text or text in record["text"]
        ]
        return found[: max(0, int(limit))]

    async def create(self, actor, record):
        if not isinstance(record, dict) or not str(record.get("text") or "").strip():
            raise CompanionFakeError("invalid_request", "memory text is required")
        memory_id = f"mem_{next(self._ids):06d}"
        entry = FakeMemory({
            "memory_id": memory_id,
            "text": str(record["text"]),
            "source": str(record.get("source") or "manual"),
            "visibility": str(record.get("visibility") or "private"),
            "revision": 1,
            "archived": False,
        })
        self._owned(actor)[memory_id] = entry
        return dict(entry)

    def _get(self, actor, memory_id):
        record = self._owned(actor).get(str(memory_id))
        if record is None:
            raise CompanionFakeError("not_found", "memory not found")
        return record

    async def update(self, actor, memory_id, changes, expected_revision):
        record = self._get(actor, memory_id)
        if not isinstance(changes, dict):
            raise CompanionFakeError("invalid_request", "changes must be an object")
        if expected_revision != record["revision"]:
            raise CompanionFakeError("conflict", "revision conflict")
        if "text" in changes:
            record["text"] = str(changes["text"] or "")
        if "visibility" in changes:
            record["visibility"] = str(changes["visibility"] or "private")
        record["revision"] += 1
        return dict(record)

    async def archive(self, actor, memory_id, expected_revision):
        record = self._get(actor, memory_id)
        if expected_revision != record["revision"]:
            raise CompanionFakeError("conflict", "revision conflict")
        record["archived"] = True
        record["revision"] += 1
        return dict(record)

    async def restore(self, actor, memory_id, expected_revision):
        record = self._get(actor, memory_id)
        if expected_revision != record["revision"]:
            raise CompanionFakeError("conflict", "revision conflict")
        record["archived"] = False
        record["revision"] += 1
        return dict(record)


class FakeChat:
    def __init__(self, app) -> None:
        self._app = app

    async def execute(self, actor, request_id, text, *, grant=None):
        app = self._app
        if app.closed:
            raise CompanionFakeError("unavailable", "application is closed")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
            raise CompanionFakeError("invalid_request", "request_id is invalid")
        text = str(text or "")
        if not text.strip():
            raise CompanionFakeError("invalid_request", "text is required")
        key = (actor["conversation_id"], request_id)
        existing = app._turns.get(key)
        if existing is not None:
            if existing["_text"] != text:
                raise CompanionFakeError("conflict", "request_id reuse with different text")
            return self._projection(existing)
        turn_id = f"turn_{len(app._turns) + 1:06d}"
        record = {
            "request_id": request_id,
            "turn_id": turn_id,
            "character_id": actor["character_id"],
            "conversation_id": actor["conversation_id"],
            "status": "accepted",
            "validated_reply": "",
            "validation": "",
            "degraded": False,
            "error_code": "",
            "_text": text,
            "_actor": dict(actor),
            "_prepared": False,
            "_notified": False,
        }
        app._turns[key] = record
        app._order.append(key)
        await app._notify_prepare(actor, request_id, text)
        scripted = app._scripted.get(request_id)
        if scripted == "pending":
            record["status"] = "running"
            return self._projection(record)
        return await self._settle(record, scripted)

    async def _settle(self, record, scripted):
        app = self._app
        if scripted == "failed":
            record.update(status="failed", error_code="unavailable", validated_reply="")
        elif scripted == "uncertain":
            record.update(status="uncertain", error_code="uncertain", validated_reply="")
        else:
            reply = app._replies.get(record["request_id"]) or app.default_reply
            record.update(status="completed", validated_reply=str(reply), validation="accepted")
        await app._notify_completed(record)
        return self._projection(record)

    async def get_turn(self, actor, request_id):
        record = self._app._turns.get((actor["conversation_id"], str(request_id)))
        if record is None or record["_actor"] != dict(actor):
            return None
        return self._projection(record)

    async def cancel(self, actor, request_id):
        """撤销一轮：排队中作废；运行中标记 cancelled（下一个闸口收敛）。"""
        record = self._app._turns.get((actor["conversation_id"], str(request_id)))
        if record is None or record["_actor"] != dict(actor):
            return None
        if record["status"] in ("completed", "failed", "uncertain"):
            return self._projection(record)
        record["cancelled"] = True
        if record["status"] == "accepted":
            record.update(status="failed", error_code="cancelled")
        return self._projection(record)

    async def capabilities(self, actor):
        return {
            "chat": True,
            "turn_query": True,
            "state": False,
            "voice": False,
            "streaming": False,
            "media": False,
            "character_id": actor["character_id"],
            "conversation_id": actor["conversation_id"],
        }

    def _projection(self, record):
        return {
            "request_id": record["request_id"],
            "turn_id": record["turn_id"],
            "status": record["status"],
            "character_id": record["character_id"],
            "conversation_id": record["conversation_id"],
            "validated_reply": record["validated_reply"],
            "validation": record["validation"],
            "degraded": record["degraded"],
            "error_code": record["error_code"],
        }


class FakeQQ:
    """``qq.handle_event``：async generator，产出结果并把接管标记写上事件。"""

    def __init__(self, app) -> None:
        self._app = app
        # 配置：这些 subject_id 的事件会被接管（写 denia_companion_turn_id 并停事件）
        self.takeover_subjects: frozenset[str] = frozenset()
        self.replies: list = []
        self.events: list = []

    async def handle_event(self, event):
        self.events.append(event)
        getter = getattr(event, "get_sender_id", None) or (lambda: "")
        subject = str(getter()) if callable(getter) else ""
        if subject in self.takeover_subjects:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter(TURN_EXTRA_KEY, f"fake-turn-{len(self.events)}")
            stop = getattr(event, "stop_event", None)
            if callable(stop):
                stop()
            for reply in self.replies:
                yield {"event": event, "text": reply}


class FakeCompanionApplication:
    def __init__(self, *, context=None, data_root=None, context_source=None, tool_source=None) -> None:
        self.context = context
        self.data_root = str(data_root or "")
        self.context_source = context_source
        self.tool_source = tool_source
        self.closed = False
        self.config: dict = {}
        self.default_reply = "（测试回复）"
        self.roles = FakeRoles(self)
        self.actors = FakeActors(self)
        self.memories = FakeMemories(self)
        self.chat = FakeChat(self)
        self.qq = FakeQQ(self)
        self._roles: dict = {}
        self._memories: dict = {}
        self._turns: dict = {}
        self._order: list = []
        # 测试编排：request_id → "completed"/"failed"/"uncertain"/"pending"；
        # request_id → 指定回复文本。
        self._scripted: dict[str, str] = {}
        self._replies: dict[str, str] = {}
        self.prepare_calls: list = []
        self.completed_calls: list = []
        self.configure_calls: list = []

    # ---- 测试编排辅助 --------------------------------------------------------

    def script(self, request_id: str, outcome: str, reply: str = "") -> None:
        self._scripted[request_id] = outcome
        if reply:
            self._replies[request_id] = reply

    def _notify_prepare_sync(self, actor, request_id, text) -> None:
        self.prepare_calls.append({"actor": dict(actor), "request_id": request_id, "text": text})

    async def _notify_prepare(self, actor, request_id, text) -> None:
        self._notify_prepare_sync(actor, request_id, text)
        source = self.context_source
        prepare = getattr(source, "prepare", None) if source is not None else None
        if callable(prepare):
            await prepare(actor, request_id, text)

    async def _notify_completed(self, record) -> None:
        if record["_notified"]:
            return  # 以 turn_id 去重：同一回合只通知一次
        record["_notified"] = True
        self.completed_calls.append({"turn_id": record["turn_id"], "status": record["status"]})
        source = self.context_source
        completed = getattr(source, "completed", None) if source is not None else None
        if callable(completed):
            await completed(dict(record["_actor"]), self.chat._projection(record))

    # ---- 契约方法 ------------------------------------------------------------

    async def configure(self, config) -> None:
        if not isinstance(config, dict):
            raise CompanionFakeError("invalid_request", "config must be an object")
        enabled = config.get("enabled")
        if not isinstance(enabled, bool):
            raise CompanionFakeError("invalid_request", "companion.enabled must be a boolean")
        provider_id = config.get("provider_id")
        if not isinstance(provider_id, str):
            raise CompanionFakeError("invalid_request", "companion.provider_id must be a string")
        default_characters = config.get("default_characters")
        if not isinstance(default_characters, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) or not value
            for key, value in default_characters.items()
        ):
            raise CompanionFakeError("invalid_request", "default_characters must map scope to character")
        steps = config.get("max_tool_steps", 8)
        if isinstance(steps, bool) or not isinstance(steps, int) or steps <= 0:
            raise CompanionFakeError("invalid_request", "max_tool_steps must be a positive integer")
        timeout = config.get("turn_timeout_seconds", 90)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise CompanionFakeError("invalid_request", "turn_timeout_seconds must be positive")
        self.config = {
            "enabled": enabled,
            "provider_id": provider_id,
            "default_characters": dict(default_characters),
            "max_tool_steps": steps,
            "turn_timeout_seconds": timeout,
        }
        self.configure_calls.append(dict(self.config))

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        pending = [self._turns[key] for key in self._order if self._turns[key]["status"] in {"accepted", "running"}]
        for record in pending:
            record.update(status="uncertain", error_code="uncertain", validated_reply="")


__all__ = [
    "CompanionFakeError",
    "FakeCompanionApplication",
    "TURN_EXTRA_KEY",
    "create_application",
]
