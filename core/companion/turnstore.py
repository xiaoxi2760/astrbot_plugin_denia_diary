"""回合账本：持久化的请求去重、查回与状态收敛。

存储：``<data_root>/ledger/turns-YYYYMM.jsonl``，按月分文件、只追加；
每次状态迁移**整条重写一行**（新行是权威版本），读取侧取每个 turn_id
的最后一条。这保证崩溃后最多丢最后一行（该回合按 interrupted 收敛），
已完成的回合永不丢。

唯一写入者：ChatService。禁止任何其他模块直接改账本。
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from . import storage
from .storage import utc_now


def new_turn_id() -> str:
    return f"turn_{uuid.uuid4().hex[:16]}"


def text_fingerprint(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TurnLedger:
    def __init__(self, data_root: Path) -> None:
        self._dir = Path(data_root) / "ledger"
        self._lock = asyncio.Lock()
        # request_id / turn_id -> 最新整条记录
        self._by_request: dict[str, dict] = {}
        self._by_turn: dict[str, dict] = {}

    # -- 启动与收敛 --------------------------------------------------------

    async def load_and_recover(self) -> int:
        """载入历史账本；把重启时仍处于 accepted/running 的回合收敛为 uncertain。

        按 turn_id 取**最终版本**判定（文件里的旧行不算数），因此重复调用幂等。
        返回收敛的回合数。这些回合的写工具结局未知：不重做、不重发，
        查回时原样返回 uncertain。
        """
        async with self._lock:
            records: list[dict] = []
            if self._dir.exists():
                for path in sorted(self._dir.glob("turns-*.jsonl")):
                    records.extend(storage.read_jsonl(path))
            latest: dict[str, dict] = {}
            order: list[str] = []
            for record in records:
                turn_id = str(record.get("turn_id", ""))
                request_id = str(record.get("request_id", ""))
                if not turn_id or not request_id:
                    continue
                if turn_id not in latest:
                    order.append(turn_id)
                latest[turn_id] = record
            recovered = 0
            for turn_id in order:
                record = latest[turn_id]
                request_id = str(record["request_id"])
                if record.get("status") in ("accepted", "running"):
                    record = dict(record)
                    record["status"] = "uncertain"
                    record["error_code"] = "interrupted_by_restart"
                    record["updated_at"] = utc_now()
                    record["recovered_at"] = utc_now()
                    await self._append(record)
                    recovered += 1
                self._by_request[request_id] = record
                self._by_turn[turn_id] = record
            return recovered

    # -- 读取 --------------------------------------------------------------

    def find_by_request(self, request_id: str) -> dict | None:
        return self._by_request.get(request_id)

    def get_by_turn(self, turn_id: str) -> dict | None:
        return self._by_turn.get(turn_id)

    # -- 写入（仅 ChatService 调用） ----------------------------------------

    async def start_turn(self, record: dict) -> dict:
        record = dict(record)
        record.setdefault("turn_id", new_turn_id())
        record.setdefault("status", "accepted")
        record.setdefault("tool_calls", [])
        record.setdefault("history_committed", False)
        record.setdefault("completed_notified", False)
        record.setdefault("cancelled", False)
        record.setdefault("delivered_channels", [])
        now = utc_now()
        record.setdefault("created_at", now)
        record["updated_at"] = now
        async with self._lock:
            if record["request_id"] in self._by_request:
                raise KeyError("duplicate request_id")  # 并发同请求：只允许建一次
            await self._append(record)
            self._by_request[record["request_id"]] = record
            self._by_turn[record["turn_id"]] = record
        return record

    async def update_turn(
        self, turn_id: str, status: str | None = None, **fields: object
    ) -> dict:
        async with self._lock:
            record = self._by_turn.get(turn_id)
            if record is None:
                raise KeyError(f"turn not in ledger: {turn_id}")
            record = dict(record)
            if status is not None:
                record["status"] = status
            record.update(fields)
            record["updated_at"] = utc_now()
            await self._append(record)
            self._by_request[record["request_id"]] = record
            self._by_turn[record["turn_id"]] = record
            return record

    async def add_tool_call(
        self, turn_id: str, call_id: str, name: str, write: bool
    ) -> dict:
        async with self._lock:
            record = self._by_turn.get(turn_id)
            if record is None:
                raise KeyError(f"turn not in ledger: {turn_id}")
            record = dict(record)
            calls = [dict(item) for item in record.get("tool_calls") or []]
            calls.append(
                {
                    "call_id": call_id,
                    "name": name,
                    "write": bool(write),
                    "dispatched_at": utc_now(),
                    "outcome": None,
                }
            )
            record["tool_calls"] = calls
            record["updated_at"] = utc_now()
            await self._append(record)
            self._by_request[record["request_id"]] = record
            self._by_turn[record["turn_id"]] = record
            return record

    async def resolve_tool_call(self, turn_id: str, call_id: str) -> dict:
        async with self._lock:
            record = self._by_turn.get(turn_id)
            if record is None:
                raise KeyError(f"turn not in ledger: {turn_id}")
            record = dict(record)
            calls = [dict(item) for item in record.get("tool_calls") or []]
            for item in calls:
                if item.get("call_id") == call_id:
                    item["outcome"] = "done"
                    item["resolved_at"] = utc_now()
            record["tool_calls"] = calls
            record["updated_at"] = utc_now()
            await self._append(record)
            self._by_request[record["request_id"]] = record
            self._by_turn[record["turn_id"]] = record
            return record

    async def mark_delivered(self, turn_id: str, channel: str) -> bool:
        """标记该回合已在某渠道投递。返回 False 表示此前已投递过（防双发）。"""
        async with self._lock:
            record = self._by_turn.get(turn_id)
            if record is None:
                raise KeyError(f"turn not in ledger: {turn_id}")
            channels = list(record.get("delivered_channels") or [])
            if channel in channels:
                return False
            record = dict(record)
            channels.append(channel)
            record["delivered_channels"] = channels
            record["updated_at"] = utc_now()
            await self._append(record)
            self._by_request[record["request_id"]] = record
            self._by_turn[record["turn_id"]] = record
            return True

    # -- 内部 --------------------------------------------------------------

    async def _append(self, record: dict) -> None:
        month = (record.get("created_at") or utc_now())[:7].replace("-", "")
        path = self._dir / f"turns-{month}.jsonl"
        await asyncio.to_thread(storage.append_jsonl, path, record)

    def pending_write_calls(self, record: dict) -> list[dict]:
        """已派发但结局不明的写工具调用（timeout/取消/崩溃时的判据）。"""
        return [
            dict(item)
            for item in record.get("tool_calls") or []
            if item.get("write") and item.get("outcome") is None
        ]
