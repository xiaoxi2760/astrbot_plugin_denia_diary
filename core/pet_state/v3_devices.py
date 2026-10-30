"""陪伴设备协议 v3 的专用凭据台账。

与 v1（``devices.py``）/ v2（``chat_devices.py``）互不相干：不读取、不升级、
不复用旧凭据文件。绑定是**服务端事实**（实例 / 角色 / 主体），客户端永远不能
在请求里自报；HTTP 层从凭据哈希反查出这条绑定后才能构造 Actor。
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime

from .devices import (
    DeviceStore,
    _IssueResult,
    _OneTimeCredential,
    _aware_iso,
    _required_text,
    _reject_json_constant,
)
from .errors import DeviceStoreError

PERMISSIONS = frozenset({"chat:write", "turn:read", "state:read"})
_BINDING = ("scope_id", "character_id", "subject_id")
_FIELDS = {"device_id", "name", "token_hash", "created_at", "permissions", *_BINDING}
_MAX_BYTES = 128 * 1024
_CREDENTIAL_RE = re.compile(r"denia3\.[A-Za-z0-9_-]{43}")
_DEVICE_ID_RE = re.compile(r"dv3_[0-9a-f]{32}")


class V3DeviceStore(DeviceStore):
    """v3 设备绑定与一次性凭据哈希（`companion-devices.json`，schema 3）。"""

    def issue(self, name, binding, permissions, now):
        label = _required_text(name, "name", 64)
        resolved = {
            key: _required_text(binding.get(key), key, 256 if key != "character_id" else 128)
            for key in _BINDING
        }
        if any(resolved[key] != binding[key] for key in _BINDING):
            raise ValueError("Binding identifiers must preserve their exact storage keys")
        grants = _permissions(permissions)
        if "chat:write" in grants and "turn:read" not in grants:
            raise ValueError("Chat requires permission to query the original turn")
        credential = "denia3." + secrets.token_urlsafe(32)
        record = {
            **resolved,
            "device_id": "dv3_" + uuid.uuid4().hex,
            "name": label,
            "permissions": grants,
            "created_at": _aware_iso(now),
            "token_hash": hashlib.sha256(credential.encode("ascii")).hexdigest(),
        }
        with self._lock:
            data = self._read()
            if len(data["devices"]) >= 16:
                raise DeviceStoreError("Active v3 device limit reached")
            data["devices"].append(record)
            self._write(data)
        return _IssueResult(ok=True, **_public(record), credential=_OneTimeCredential(credential))

    def authenticate(self, credential):
        if not isinstance(credential, str) or not _CREDENTIAL_RE.fullmatch(credential):
            return None
        digest = hashlib.sha256(credential.encode("ascii")).hexdigest()
        with self._lock:
            try:
                data = self._read()
            except DeviceStoreError:
                return None
            found = None
            for record in data["devices"]:
                if hmac.compare_digest(record["token_hash"], digest):
                    found = _public(record)
            return found

    def list_devices(self):
        with self._lock:
            return [_public(record) for record in self._read()["devices"]]

    def _read(self):
        try:
            if self.path.is_symlink() or self.path.is_junction():
                raise DeviceStoreError("V3 device ledger path is unavailable")
            with self.path.open("rb") as source:
                raw = source.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise DeviceStoreError("V3 device ledger is too large")
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except FileNotFoundError:
            return {"schema": 3, "devices": []}
        except DeviceStoreError:
            raise
        except (OSError, UnicodeError, ValueError) as error:
            raise DeviceStoreError("V3 device ledger is unavailable") from error
        _validate(data)
        return data

    def _write(self, data):
        _validate(data)
        if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > _MAX_BYTES:
            raise DeviceStoreError("V3 device ledger is too large")
        super()._write(data)


def _permissions(value):
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(not isinstance(item, str) or item not in PERMISSIONS for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError("Invalid v3 permissions")
    return sorted(value)


def _public(record):
    return {key: copy.deepcopy(value) for key, value in record.items() if key != "token_hash"}


def _validate(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "devices"}
        or type(data["schema"]) is not int
        or data["schema"] != 3
        or not isinstance(data["devices"], list)
        or len(data["devices"]) > 16
    ):
        raise DeviceStoreError("Invalid v3 device ledger")
    ids, hashes = set(), set()
    try:
        for record in data["devices"]:
            if not isinstance(record, dict) or set(record) != _FIELDS:
                raise ValueError("Invalid record fields")
            for key in (*_BINDING, "device_id", "name"):
                maximum = 128 if key == "character_id" else (256 if key == "scope_id" else 64)
                value = _required_text(record[key], key, maximum)
                if value != record[key] or any(ord(char) < 32 or ord(char) == 127 for char in value):
                    raise ValueError("Invalid identifier")
            if not _DEVICE_ID_RE.fullmatch(record["device_id"]):
                raise ValueError("Invalid device identity")
            if not isinstance(record["token_hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", record["token_hash"]):
                raise ValueError("Invalid credential hash")
            if record["device_id"] in ids or record["token_hash"] in hashes:
                raise ValueError("Duplicate device identity")
            ids.add(record["device_id"])
            hashes.add(record["token_hash"])
            if _permissions(record["permissions"]) != record["permissions"]:
                raise ValueError("Unnormalized permissions")
            if "chat:write" in record["permissions"] and "turn:read" not in record["permissions"]:
                raise ValueError("Chat needs turn queries")
            created = datetime.fromisoformat(record["created_at"])
            if created.tzinfo is None or created.utcoffset() is None:
                raise ValueError("Invalid timestamp")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise DeviceStoreError("Invalid v3 device record") from error
