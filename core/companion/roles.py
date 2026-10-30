"""角色服务：全新人设的创建/修改/启停，稳定 character_id + 递增 revision。

存储：``<data_root>/roles/<scope>/characters.json``。
角色身份只由服务端生成的 ``character_id`` 决定——显示名/风格/人设正文修改
不改变身份；聊天历史按 conversation_id（内嵌 character_id）归档，因此改风格
不分裂会话。禁止任何"从旧预设导入"的路径。
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from .._log import logger
from . import errors, storage
from .storage import utc_now
from .types import Role

SCHEMA_VERSION = 1

_UPDATABLE_FIELDS = (
    "display_name",
    "persona_text",
    "style_text",
    "relationship_boundaries",
    "enabled",
)


class RoleService:
    def __init__(self, data_root: Path) -> None:
        self._data_root = Path(data_root)
        self._locks: dict[str, asyncio.Lock] = {}
        self._cache: dict[str, dict[str, dict]] = {}
        # persona sink：由 adapters 层注入，把人设同步到宿主 PersonaManager（可选）
        self.persona_sink = None

    # -- 内部 -----------------------------------------------------------

    def _scope_dir(self, scope_id: str) -> Path:
        return self._data_root / "roles" / storage.safe_filename(scope_id)

    def _scope_path(self, scope_id: str) -> Path:
        return self._scope_dir(scope_id) / "characters.json"

    def _lock(self, scope_id: str) -> asyncio.Lock:
        lock = self._locks.get(scope_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope_id] = lock
        return lock

    def _load_scope(self, scope_id: str) -> dict:
        if scope_id in self._cache:
            return self._cache[scope_id]
        data = storage.read_json(self._scope_path(scope_id), None)
        if not isinstance(data, dict) or not isinstance(data.get("characters"), dict):
            data = {"schema_version": SCHEMA_VERSION, "characters": {}}
        self._cache[scope_id] = data
        return data

    async def _persist_scope(self, scope_id: str) -> None:
        data = self._cache.get(scope_id)
        if data is not None:
            await asyncio.to_thread(
                storage.atomic_write_json, self._scope_path(scope_id), data
            )

    @staticmethod
    def _to_role(scope_id: str, record: dict) -> Role:
        record = dict(record)
        record["scope_id"] = scope_id
        return Role.from_dict(record)

    @staticmethod
    def _validate_definition(definition: dict, *, partial: bool) -> dict:
        if not isinstance(definition, dict):
            raise errors.invalid_request("角色定义必须是对象")
        cleaned: dict = {}
        for key in _UPDATABLE_FIELDS:
            if key not in definition:
                continue
            value = definition[key]
            if key == "enabled":
                if not isinstance(value, bool):
                    raise errors.invalid_request("enabled 必须是布尔值")
                cleaned[key] = value
            else:
                if not isinstance(value, str):
                    raise errors.invalid_request(f"{key} 必须是字符串")
                cleaned[key] = value.strip()
        if not partial and not cleaned.get("display_name"):
            raise errors.invalid_request("display_name 不能为空")
        if "display_name" in cleaned and not cleaned["display_name"]:
            raise errors.invalid_request("display_name 不能为空")
        return cleaned

    # -- 公共 API（契约） -------------------------------------------------

    async def create(self, scope_id: str, definition: dict) -> Role:
        if not isinstance(scope_id, str) or not scope_id:
            raise errors.invalid_request("scope_id 不能为空")
        cleaned = self._validate_definition(definition, partial=False)

        async with self._lock(scope_id):
            data = self._load_scope(scope_id)
            character_id = f"chr_{uuid.uuid4().hex[:12]}"
            now = utc_now()
            record = {
                "character_id": character_id,
                "display_name": cleaned["display_name"],
                "persona_text": cleaned.get("persona_text", ""),
                "style_text": cleaned.get("style_text", ""),
                "relationship_boundaries": cleaned.get("relationship_boundaries", ""),
                "enabled": bool(cleaned.get("enabled", True)),
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            }
            data["characters"][character_id] = record
            await self._persist_scope(scope_id)
        role = self._to_role(scope_id, record)
        await self._sync_persona(scope_id, role, create=True)
        return role

    async def list(self, scope_id: str) -> list[Role]:
        data = self._load_scope(scope_id)
        roles = [
            self._to_role(scope_id, record)
            for record in data["characters"].values()
        ]
        roles.sort(key=lambda role: (role.created_at, role.character_id))
        return roles

    async def get(self, scope_id: str, character_id: str) -> Role | None:
        data = self._load_scope(scope_id)
        record = data["characters"].get(character_id)
        if record is None:
            return None
        return self._to_role(scope_id, record)

    async def update(
        self,
        scope_id: str,
        character_id: str,
        changes: dict,
        expected_revision: int,
    ) -> Role:
        cleaned = self._validate_definition(changes, partial=True)
        if not cleaned:
            raise errors.invalid_request("没有任何可更新的字段")

        async with self._lock(scope_id):
            data = self._load_scope(scope_id)
            record = data["characters"].get(character_id)
            if record is None:
                raise errors.not_found("角色不存在")
            if int(record.get("revision", 1)) != int(expected_revision):
                raise errors.conflict(
                    f"角色修订冲突：当前 revision={record.get('revision')}"
                    f"，请求基于 revision={expected_revision}"
                )
            record.update(cleaned)
            record["revision"] = int(record["revision"]) + 1
            record["updated_at"] = utc_now()
            await self._persist_scope(scope_id)
        role = self._to_role(scope_id, record)
        await self._sync_persona(scope_id, role, create=False)
        return role

    # -- 宿主人设同步（可选，失败不影响角色本身） ---------------------------

    async def _sync_persona(self, scope_id: str, role: Role, *, create: bool) -> None:
        sink = self.persona_sink
        if sink is None:
            return
        try:
            if create:
                await sink.create_persona(scope_id, role)
            else:
                await sink.update_persona(scope_id, role)
        except Exception as exc:  # noqa: BLE001 - 人设同步尽力而为
            logger.warning(f"[companion] 宿主人设同步失败（不影响角色数据）: {exc}")
