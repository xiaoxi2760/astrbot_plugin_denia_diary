"""陪伴内核自己的文件层：原子写 + JSONL 追加。

不复用 ``core/storage.py``（那是任务二的日记布局），这里自足且更小。
所有写盘都走「临时文件 + ``os.replace``」或「单行追加 + flush/fsync」，
重启后的半行由 JSONL 读取侧忽略坏行兜底。
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError):
        return default


def atomic_write_json(path: Path, data: Any) -> None:
    ensure_dir(path.parent)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def append_jsonl(path: Path, record: dict) -> None:
    ensure_dir(path.parent)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def read_jsonl(path: Path) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return []
    except OSError:
        return []
    records: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue  # 半行（崩溃残留）直接忽略
        if isinstance(data, dict):
            records.append(data)
    return records


def atomic_write_jsonl(path: Path, records: list[dict]) -> None:
    """整文件重写 JSONL（记忆库的 update/archive 走这条，先整后替换）。"""
    ensure_dir(path.parent)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def safe_filename(name: str) -> str:
    """把 scope/character/subject 之类的 id 变成单个安全路径段。"""
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)
    return cleaned.strip("._") or "_"


def utc_now() -> str:
    """统一时间戳：UTC ISO8601 毫秒。内核不依赖宿主时区配置。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


async def with_lock(lock: Any, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """在 ``asyncio.Lock`` 下执行协程工厂（存储层写互斥的统一入口）。"""
    async with lock:
        return await coro_factory()
