"""权限名单与亲密对象名单（两个独立名单，绝不合流）。

存储：``<data_root>/access/<scope>/access.json``：
``{"schema_version": 2, "chat_roster": [...], "chat_roster_configured": true|false, "intimate": [...]}``

- ``chat_roster``：本实例允许聊天的主体名单。**两种状态必须分得开**：
  - **未配置**（``chat_roster_configured`` 为 false）：名单不生效，放行全部主体。
    空数据启动时不能把所有入口锁死。
  - **已配置**（``chat_roster_configured`` 为 true）：名单是硬约束，不在名单内的
    主体一律 forbidden——**已配置为空 = 谁都不许聊**，与"未配置"是两回事。
- ``intimate``：亲密对象名单，只影响记忆/日记等可见范围的判定，
  与管理员权限、聊天许可互不推导。

QQ 与设备走**同一个**判定：``ActorService.for_subject`` 里的 ``allows_chat``，
设备凭据不构成"任意主体的 QQ 授权"——它只能代表签发时绑定的那一个主体。
"""

from __future__ import annotations

import asyncio

from . import storage

SCHEMA_VERSION = 2

MODE_UNCONFIGURED = "unconfigured"
"""未配置：名单不生效（放行全部主体）。"""

MODE_ALLOW_LIST = "allow_list"
"""已配置：名单是硬约束（空名单 = 谁都不许聊）。"""

MODES = (MODE_UNCONFIGURED, MODE_ALLOW_LIST)


class AccessPolicy:
    def __init__(self, base_dir) -> None:
        self._base = base_dir
        self._locks: dict[str, asyncio.Lock] = {}
        self._cache: dict[str, dict] = {}

    def _path(self, scope_id: str):
        return self._base / storage.safe_filename(scope_id) / "access.json"

    def _lock(self, scope_id: str) -> asyncio.Lock:
        lock = self._locks.get(scope_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope_id] = lock
        return lock

    def _load(self, scope_id: str) -> dict:
        if scope_id in self._cache:
            return self._cache[scope_id]
        data = storage.read_json(self._path(scope_id), None)
        if not isinstance(data, dict):
            data = {"schema_version": SCHEMA_VERSION, "chat_roster": [],
                    "chat_roster_configured": False, "intimate": []}
        data.setdefault("chat_roster", [])
        data.setdefault("intimate", [])
        # 旧文件没有 configured 标记：**非空名单视为已配置**，空名单视为未配置
        # （与旧语义一致：空 = 不限制）。
        data["chat_roster_configured"] = bool(
            data.get("chat_roster_configured", bool(data.get("chat_roster")))
        )
        data["schema_version"] = SCHEMA_VERSION
        self._cache[scope_id] = data
        return data

    async def _persist(self, scope_id: str, data: dict) -> None:
        await asyncio.to_thread(storage.atomic_write_json, self._path(scope_id), data)

    @staticmethod
    def _clean_ids(subject_ids) -> list[str]:
        if not isinstance(subject_ids, list):
            raise ValueError("名单必须是字符串列表")
        seen: list[str] = []
        for item in subject_ids:
            text = str(item).strip()
            if text and text not in seen:
                seen.append(text)
        return seen

    # -- 查询（热路径，读缓存） -------------------------------------------

    async def allows_chat(self, scope_id: str, subject_id: str) -> bool:
        """聊天许可判定：QQ 与设备共用这一个判定。

        - 未配置 → 放行（空数据启动不能锁死所有入口）；
        - 已配置 → 名单是硬约束，**空名单＝谁都不许聊**。
        """
        data = self._load(scope_id)
        if not data.get("chat_roster_configured"):
            return True
        return str(subject_id) in (data.get("chat_roster") or [])

    async def is_intimate(self, scope_id: str, subject_id: str) -> bool:
        return str(subject_id) in (self._load(scope_id).get("intimate") or [])

    async def snapshot(self, scope_id: str) -> dict:
        data = self._load(scope_id)
        configured = bool(data.get("chat_roster_configured"))
        return {
            "chat_roster": list(data.get("chat_roster") or []),
            "chat_roster_configured": configured,
            "chat_roster_mode": MODE_ALLOW_LIST if configured else MODE_UNCONFIGURED,
            "intimate": list(data.get("intimate") or []),
        }

    # -- 管理 -------------------------------------------------------------

    async def set_chat_roster(self, scope_id: str, subject_ids, *, configured: bool = True) -> None:
        """保存聊天许可名单。

        ``configured=True`` 表示"已配置"（名单为空＝谁都不许聊）；
        ``configured=False`` 表示恢复"未配置"（不限制）。
        """
        cleaned = self._clean_ids(subject_ids)
        async with self._lock(scope_id):
            data = self._load(scope_id)
            data["chat_roster"] = cleaned
            data["chat_roster_configured"] = bool(configured)
            await self._persist(scope_id, data)

    async def clear_chat_roster(self, scope_id: str) -> None:
        """恢复"未配置"：名单不生效，放行全部主体。"""
        await self.set_chat_roster(scope_id, [], configured=False)

    async def set_intimate_subjects(self, scope_id: str, subject_ids) -> None:
        cleaned = self._clean_ids(subject_ids)
        async with self._lock(scope_id):
            data = self._load(scope_id)
            data["intimate"] = cleaned
            await self._persist(scope_id, data)
