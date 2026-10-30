"""长期记忆：人物事实/偏好，一条一个文件行，可见范围在服务端判定。

存储：``<data_root>/memories/<scope>/<character>.jsonl``，每行一条完整记录
（update/archive/restore 也整行追加）。**只有一个真实实现**——轻量 JSONL +
关键词召回，理由见交付记录：p-memory 的 embedding/依赖在手机
Ubuntu/Python/架构上未实测，不能宣称可用；也不并排堆多个自动降级后端。

可见性（默认 ``subject``）：
- ``subject``：只对归属主体本人与该角色的会话可见；
- ``character``：对该角色在本实例下的**任何**已授权主体可见
  （共享必须显式选择，不存在 public 回落）。

**读可见 ≠ 写归属**：共享（``character``）只放开"看"，不放开"改"。
update/archive/restore 要求调用方就是这条记忆的归属主体
（``entry.subject_id == actor.subject_id``），非所有者一律 forbidden。

归属永远来自 Actor：record 里携带的归属字段一律拒绝，不能越权指认。
日记经历/约定归任务二的日记模块，这里不做日记全文循环抽取。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path

from .._log import logger
from . import errors, storage
from .storage import utc_now
from .types import Actor, Memory

SCHEMA_VERSION = 1
_TOKEN = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


class MemoryService:
    def __init__(self, data_root: Path) -> None:
        self._data_root = Path(data_root)
        self._locks: dict[str, asyncio.Lock] = {}
        self._cache: dict[tuple[str, str], dict[str, dict]] = {}
        self._role_lookup = None  # (scope_id, character_id) -> Role | None，bootstrap 注入

    def bind_role_lookup(self, lookup) -> None:
        """注入角色查询，使记忆访问在角色缺失/禁用时直接拒绝（不回落）。"""
        self._role_lookup = lookup

    # -- 存储细节 -----------------------------------------------------------

    def _path(self, scope_id: str, character_id: str) -> Path:
        return (
            self._data_root
            / "memories"
            / storage.safe_filename(scope_id)
            / f"{storage.safe_filename(character_id)}.jsonl"
        )

    def _lock(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _load(self, scope_id: str, character_id: str) -> dict[str, dict]:
        key = (scope_id, character_id)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        records: dict[str, dict] = {}
        for item in storage.read_jsonl(self._path(scope_id, character_id)):
            memory_id = str(item.get("memory_id", ""))
            if memory_id:
                records[memory_id] = item
        self._cache[key] = records
        return records

    async def _persist(self, scope_id: str, character_id: str, records: dict[str, dict]) -> None:
        lines = list(records.values())
        await asyncio.to_thread(
            storage.atomic_write_jsonl, self._path(scope_id, character_id), lines
        )

    @staticmethod
    def _check_role_gate(actor: Actor, role_enabled: bool | None) -> None:
        if actor.scope_id is None or not actor.character_id:
            raise errors.invalid_request("缺少实例或角色，拒绝访问记忆")
        if role_enabled is False:
            raise errors.forbidden("角色已禁用，暂停记忆访问")

    async def _check_role_alive(self, actor: Actor) -> None:
        """经注入的 role_lookup 复核角色存在且启用（未注入则跳过）。"""
        if self._role_lookup is None:
            return
        role = await self._role_lookup(actor.scope_id, actor.character_id)
        if role is None:
            raise errors.not_found("该实例下没有这个角色，拒绝访问记忆")
        if not role.enabled:
            raise errors.forbidden("角色已禁用，暂停记忆访问")

    async def get_visible(self, actor: Actor, memory_id: str) -> Memory | None:
        """按 id 取一条**对该 Actor 可见且未归档**的记忆（记忆更正工具用）。"""
        self._check_role_gate(actor, None)
        await self._check_role_alive(actor)
        records = self._load(actor.scope_id, actor.character_id)
        entry = records.get(str(memory_id or ""))
        if entry is None or not self._visible_to(entry, actor):
            return None
        if bool(entry.get("archived", False)):
            return None
        return Memory.from_dict(entry)

    @staticmethod
    def _clean_fields(
        record: dict, *, require_text: bool, allow_source: bool
    ) -> dict:
        """校验并只返回**显式传入**的字段（没传的字段不出现在结果里）。

        旧实现给每个字段补默认值，``update`` 只传 ``{"visibility": ...}`` 时
        正文被补成空串——一句"只改可见性"就把内容抹了。

        归属字段（scope/character/subject/memory_id）永远由服务端决定，
        调用方自带即拒绝。
        """
        if not isinstance(record, dict):
            raise errors.invalid_request("记忆记录必须是对象")
        for owner_key in ("scope_id", "character_id", "subject_id", "memory_id"):
            if owner_key in record:
                raise errors.invalid_request(f"记忆归属字段 {owner_key} 由服务端决定，不能自带")
        cleaned: dict = {}
        if "text" in record:
            text = record.get("text")
            if not isinstance(text, str) or not text.strip():
                # 显式传空正文 = 非法（不能默默把内容清掉）
                raise errors.invalid_request("记忆正文不能为空")
            cleaned["text"] = text.strip()
        elif require_text:
            raise errors.invalid_request("记忆正文不能为空")
        if "source" in record:
            if not allow_source:
                raise errors.invalid_request("记忆来源不可修改")
            source = record.get("source")
            if source not in ("model", "user", "system"):
                raise errors.invalid_request(f"未知记忆来源: {source!r}")
            cleaned["source"] = source
        if "visibility" in record:
            visibility = record.get("visibility")
            if visibility not in ("subject", "character"):
                raise errors.invalid_request(
                    "visibility 只支持 subject / character；不存在 public 回落"
                )
            cleaned["visibility"] = visibility
        return cleaned

    # -- 公共 API（契约） -----------------------------------------------------

    async def create(
        self, actor: Actor, record: dict, *, role_enabled: bool | None = None
    ) -> Memory:
        cleaned = self._clean_fields(record, require_text=True, allow_source=True)
        self._check_role_gate(actor, role_enabled)
        await self._check_role_alive(actor)
        key = (actor.scope_id, actor.character_id)
        memory_id = f"mem_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        entry = {
            "memory_id": memory_id,
            "scope_id": actor.scope_id,
            "character_id": actor.character_id,
            "subject_id": actor.subject_id,
            "text": cleaned["text"],
            "source": cleaned.get("source", "user"),
            "visibility": cleaned.get("visibility", "subject"),
            "revision": 1,
            "archived": False,
            "created_at": now,
            "updated_at": now,
        }
        async with self._lock(key):
            records = self._load(*key)
            records[memory_id] = entry
            await self._persist(*key, records)
        return Memory.from_dict(entry)

    async def update(
        self,
        actor: Actor,
        memory_id: str,
        changes: dict,
        expected_revision: int,
        *,
        role_enabled: bool | None = None,
    ) -> Memory:
        cleaned = self._clean_fields(changes, require_text=False, allow_source=False)
        if not cleaned:
            raise errors.invalid_request("没有任何可更新的字段")
        self._check_role_gate(actor, role_enabled)
        await self._check_role_alive(actor)
        key = (actor.scope_id, actor.character_id)
        async with self._lock(key):
            records = self._load(*key)
            entry = records.get(memory_id)
            if entry is None or not self._visible_to(entry, actor):
                raise errors.not_found("记忆不存在或不可见")
            if not self._owned_by(entry, actor):
                # 共享只放开读：改写/归档/恢复仍要归属本人
                raise errors.forbidden("这条记忆属于其他主体，不能改写")
            if int(entry.get("revision", 1)) != int(expected_revision):
                raise errors.conflict(
                    f"记忆修订冲突：当前 revision={entry.get('revision')}"
                )
            if bool(entry.get("archived", False)):
                raise errors.conflict("记忆已归档，先恢复再修改")
            for field_name in ("text", "visibility"):
                if field_name in cleaned:
                    entry[field_name] = cleaned[field_name]
            entry["revision"] = int(entry["revision"]) + 1
            entry["updated_at"] = utc_now()
            await self._persist(*key, records)
        return Memory.from_dict(entry)

    async def archive(
        self, actor: Actor, memory_id: str, expected_revision: int,
        *, role_enabled: bool | None = None,
    ) -> Memory:
        return await self._set_archived(
            actor, memory_id, expected_revision, True, role_enabled=role_enabled
        )

    async def restore(
        self, actor: Actor, memory_id: str, expected_revision: int,
        *, role_enabled: bool | None = None,
    ) -> Memory:
        return await self._set_archived(
            actor, memory_id, expected_revision, False, role_enabled=role_enabled
        )

    async def _set_archived(
        self,
        actor: Actor,
        memory_id: str,
        expected_revision: int,
        archived: bool,
        *,
        role_enabled: bool | None,
    ) -> Memory:
        self._check_role_gate(actor, role_enabled)
        await self._check_role_alive(actor)
        key = (actor.scope_id, actor.character_id)
        async with self._lock(key):
            records = self._load(*key)
            entry = records.get(memory_id)
            if entry is None or not self._visible_to(entry, actor):
                raise errors.not_found("记忆不存在或不可见")
            if not self._owned_by(entry, actor):
                raise errors.forbidden("这条记忆属于其他主体，不能归档或恢复")
            if int(entry.get("revision", 1)) != int(expected_revision):
                raise errors.conflict(
                    f"记忆修订冲突：当前 revision={entry.get('revision')}"
                )
            if bool(entry.get("archived", False)) == archived:
                raise errors.conflict("记忆已处于目标状态")
            entry["archived"] = archived
            entry["revision"] = int(entry["revision"]) + 1
            entry["updated_at"] = utc_now()
            await self._persist(*key, records)
        return Memory.from_dict(entry)

    async def search(
        self,
        actor: Actor,
        query: str,
        limit: int = 20,
        *,
        role_enabled: bool | None = None,
        include_archived: bool = False,
    ) -> list[Memory]:
        """按关键词召回可见记忆。缺实例/角色或跨主体都直接拒绝，不回落 public。"""
        if not isinstance(query, str) or not query.strip():
            raise errors.invalid_request("查询词不能为空")
        self._check_role_gate(actor, role_enabled)
        await self._check_role_alive(actor)
        hits = self._visible_entries(actor, include_archived=include_archived)
        ranked = _rank(query, hits)
        return [Memory.from_dict(entry) for entry in ranked[: max(1, int(limit))]]

    # -- 可见性 -------------------------------------------------------------

    def _visible_entries(
        self, actor: Actor, *, include_archived: bool = False
    ) -> list[dict]:
        records = self._load(actor.scope_id, actor.character_id)
        return [
            entry
            for entry in records.values()
            if self._visible_to(entry, actor)
            and (include_archived or not bool(entry.get("archived", False)))
        ]

    @staticmethod
    def _visible_to(entry: dict, actor: Actor) -> bool:
        """**读**可见性：共享（character）对本角色的任何已授权主体可见。"""
        if entry.get("scope_id") != actor.scope_id:
            return False
        if entry.get("character_id") != actor.character_id:
            return False
        if entry.get("visibility") == "character":
            return True  # 显式共享给该角色全部已授权主体
        return entry.get("subject_id") == actor.subject_id

    @staticmethod
    def _owned_by(entry: dict, actor: Actor) -> bool:
        """**写**归属：只有归属主体本人能改写/归档/恢复这条记忆。

        与 :meth:`_visible_to` 分开——共享只放开"看"，不放开"改"。
        """
        return str(entry.get("subject_id") or "") == str(actor.subject_id or "")

    # -- 供提示词注入的简短摘要 -----------------------------------------------

    async def digest_for_prompt(self, actor: Actor, query: str, limit: int = 6) -> str:
        """与用户输入相关的记忆摘要；失败不阻断聊天。"""
        try:
            if query.strip():
                memories = await self.search(actor, query, limit=limit)
            else:
                entries = sorted(
                    self._visible_entries(actor),
                    key=lambda entry: str(entry.get("updated_at", "")),
                    reverse=True,
                )
                memories = [Memory.from_dict(entry) for entry in entries[:limit]]
        except Exception as exc:  # noqa: BLE001 - 记忆摘要失败不阻断聊天
            logger.warning(f"[companion] 记忆摘要失败: {exc}")
            return ""
        return "\n".join(f"- {memory.text}" for memory in memories)


def _rank(query: str, entries: list[dict]) -> list[dict]:
    """无依赖的关键词召回：token 交集 + 子串加成；平手按更新时间新→旧。"""
    query_tokens = set(_TOKEN.findall(query.lower()))
    scored: list[tuple[float, str, dict]] = []
    for entry in entries:
        text = str(entry.get("text", ""))
        tokens = set(_TOKEN.findall(text.lower()))
        overlap = len(query_tokens & tokens) if query_tokens else 0
        base = overlap / max(1, len(query_tokens)) if query_tokens else 0.0
        lowered = text.lower()
        bonus = sum(0.1 for token in query_tokens if token and token in lowered)
        score = base * 10.0 + bonus
        if score > 0:
            scored.append((score, str(entry.get("updated_at", "")), entry))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored]
