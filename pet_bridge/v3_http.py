"""陪伴设备协议 v3 的 HTTP 路由（contracts/companion-v3/README.md 的传输实现）。

只做传输：鉴权形状、限流、字段白名单、状态码映射。身份构造、角色校验、
聊天执行全部在回调（``integration`` 层）完成——客户端不能自报实例/角色/主体，
本层也从不把请求里的任何身份字段透传给业务。
"""
from __future__ import annotations

import json
import re
from collections import OrderedDict, deque
from time import monotonic

from .server import _BEARER_RE, _call

_PREFIX = "/api/pet/v3"
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_MAX_BODY_BYTES = 16384
_MAX_RESPONSE_BYTES = 65536

# contracts/companion-v3/README.md 的 error_code → HTTP 状态映射。
_STATUS_BY_CODE = {
    "invalid_request": 400,
    "not_found": 404,
    "forbidden": 403,
    "conflict": 409,
    "uncertain": 409,
    "unavailable": 503,
    "unauthorized": 401,
    "method_not_allowed": 405,
    "rate_limited": 429,
    "request_too_large": 413,
}


class V3BusinessError(Exception):
    """业务层想以协议错误码拒绝请求时抛出（不携带私密内容）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = str(code)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


class V3CompanionHTTP:
    def __init__(self, parent, callbacks) -> None:
        self.parent = parent
        self.callbacks = dict(callbacks)
        self.devices: OrderedDict[str, deque] = OrderedDict()

    def register(self, app) -> None:
        app.router.add_route("*", _PREFIX + "/capabilities", self.capabilities)
        app.router.add_route("*", _PREFIX + "/chat", self.chat)
        # turns：GET 查回，DELETE 撤销（同一个路径，按方法分流）
        app.router.add_route("*", _PREFIX + "/turns/{request_id}", self.turns)
        app.router.add_route("*", _PREFIX + "/state", self.state)

    # ---- 响应 ---------------------------------------------------------------

    def _json(self, status, data):
        from aiohttp import web

        try:
            body = json.dumps(
                {"protocol_version": 3, **data},
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("Oversized response")
        except (ValueError, TypeError, UnicodeError):
            status, body = 503, b'{"protocol_version":3,"ok":false,"error_code":"unavailable"}'
        return web.Response(
            status=status,
            body=body,
            content_type="application/json",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    def _error(self, code):
        return self._json(_STATUS_BY_CODE.get(code, 503), {"ok": False, "error_code": code})

    # ---- 鉴权 ---------------------------------------------------------------

    async def _authorize(self, request, method, permission=None):
        if self.parent._check_request_rate(request.remote) is not None:
            return None, self._ratelimited()
        if request.method != method:
            return None, self._error("method_not_allowed")
        match = _BEARER_RE.fullmatch(request.headers.get("Authorization", ""))
        if match is None or request.query_string:
            return None, self._error("unauthorized")
        if request.headers.get("Origin") is not None:
            return None, self._error("forbidden")
        try:
            binding = await _call(self.callbacks["authenticate"], match.group(1))
        except PermissionError:
            return None, self._error("forbidden")
        except Exception:
            return None, self._error("unavailable")
        if not isinstance(binding, dict):
            return None, self._error("unauthorized")
        if any(
            not isinstance(binding.get(key), str) or not binding[key] or len(binding[key]) > 256
            for key in ("device_id", "scope_id", "character_id", "subject_id")
        ):
            return None, self._error("forbidden")
        device = binding.get("device_id")
        if not isinstance(device, str) or not device.startswith("dv3_") or not isinstance(
            binding.get("permissions"), (list, tuple)
        ):
            return None, self._error("forbidden")
        if permission and permission not in binding["permissions"]:
            return None, self._error("forbidden")
        now = monotonic()
        events = self.devices.pop(device, deque())
        while events and events[0] <= now - 1:
            events.popleft()
        if len(events) >= 8:
            self.devices[device] = events
            return None, self._ratelimited()
        events.append(now)
        self.devices[device] = events
        while len(self.devices) > 32:
            self.devices.popitem(last=False)
        return binding, None

    def _ratelimited(self):
        response = self._error("rate_limited")
        response.headers["Retry-After"] = "1"
        return response

    # ---- 端点 ---------------------------------------------------------------

    async def capabilities(self, request):
        binding, error = await self._authorize(request, "GET")
        if error is not None:
            return error
        try:
            data = await _call(self.callbacks["capabilities"], dict(binding))
            if not isinstance(data, dict) or not data.get("ok"):
                return self._error("unavailable")
            caps = data.get("capabilities")
            if not isinstance(caps, dict):
                return self._error("unavailable")
            return self._json(200, {
                "ok": True,
                "device_id": binding["device_id"],
                "agent_id": data.get("agent_id", ""),
                "character_id": binding["character_id"],
                "scope_id": binding["scope_id"],
                "capabilities": caps,
            })
        except PermissionError:
            return self._error("forbidden")
        except V3BusinessError as error:
            return self._error(error.code)
        except Exception:
            return self._error("unavailable")

    async def chat(self, request):
        binding, error = await self._authorize(request, "POST", "chat:write")
        if error is not None:
            return error
        try:
            if request.content_length is not None and request.content_length > _MAX_BODY_BYTES:
                return self._error("request_too_large")
            raw = await request.read()
            if len(raw) > _MAX_BODY_BYTES:
                return self._error("request_too_large")
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
            if not isinstance(body, dict) or set(body) != {"request_id", "text"}:
                return self._error("invalid_request")
            request_id, text = body["request_id"], body["text"]
            if (
                not isinstance(request_id, str)
                or not _REQUEST_ID.fullmatch(request_id)
                or not isinstance(text, str)
                or not text.strip()
                or len(text) > 4000
            ):
                return self._error("invalid_request")
            if len(text.encode("utf-8")) > 16000 or any(
                ord(char) < 32 and char not in "\n\t" for char in text
            ):
                return self._error("invalid_request")
        except Exception:
            return self._error("invalid_request")
        # 回调签名：chat(binding, request_id, text)——request_id 显式进 *args。
        return await self._execute_turn(binding, request_id, self.callbacks["chat"], request_id, text)

    async def turns(self, request):
        """``/turns/{request_id}``：GET 查回、DELETE 撤销本回合。"""
        if request.method == "DELETE":
            return await self.cancel(request)
        if request.method != "GET":
            return self._error("method_not_allowed")
        return await self.query(request)

    async def query(self, request):
        binding, error = await self._authorize(request, "GET", "turn:read")
        if error is not None:
            return error
        request_id = request.match_info.get("request_id", "")
        if not _REQUEST_ID.fullmatch(request_id):
            return self._error("invalid_request")
        # 回调签名：query(binding, request_id)。
        return await self._execute_turn(binding, request_id, self.callbacks["query"], request_id)

    async def cancel(self, request):
        """设备侧主动撤销本回合：DELETE /api/pet/v3/turns/{request_id}。

        撤销后该回合不再写历史、不再派发写工具；设备端可据此丢弃本地待恢复记录。
        """
        callback = self.callbacks.get("cancel")
        if callback is None:
            return self._error("unavailable")
        binding, error = await self._authorize(request, "DELETE", "chat:write")
        if error is not None:
            return error
        request_id = request.match_info.get("request_id", "")
        if not _REQUEST_ID.fullmatch(request_id):
            return self._error("invalid_request")
        try:
            record = await _call(callback, dict(binding), request_id)
        except PermissionError:
            return self._error("forbidden")
        except V3BusinessError as error:
            return self._error(error.code)
        except Exception:
            return self._error("unavailable")
        if not isinstance(record, dict) or record.get("request_id") != request_id:
            return self._error("not_found")
        status = record.get("status")
        if status not in {"accepted", "running", "completed", "failed", "uncertain"}:
            return self._error("unavailable")
        payload = {
            "device_id": binding["device_id"],
            "request_id": request_id,
            "turn_id": str(record.get("turn_id") or ""),
            "status": status,
            "character_id": record.get("character_id", ""),
            "conversation_id": record.get("conversation_id", ""),
            "validated_reply": "",
            "validation": str(record.get("validation") or ""),
            "degraded": bool(record.get("degraded")),
            "error_code": str(record.get("error_code") or ""),
        }
        return self._json(200, {"ok": True, **payload})

    async def state(self, request):
        binding, error = await self._authorize(request, "GET", "state:read")
        if error is not None:
            return error
        try:
            data = await _call(self.callbacks["state"], dict(binding))
            if not isinstance(data, dict):
                return self._error("unavailable")
            return self._json(200, {"ok": True, "device_id": binding["device_id"], **data})
        except PermissionError:
            return self._error("forbidden")
        except V3BusinessError as error:
            return self._error(error.code)
        except Exception:
            return self._error("unavailable")

    # ---- 回合执行与投影 ------------------------------------------------------

    async def _execute_turn(self, binding, request_id, callback, *args):
        """chat / turns 共用：调用业务回调并把 TurnResult 投影成协议响应。

        ``request_id`` 同时是本方法的命名参数（响应投影要用）和回调的第一个
        位置参（业务签名要）——调用方必须各传一次。"""
        try:
            record = await _call(callback, dict(binding), *args)
            if record is None:
                return self._error("not_found")
            if not isinstance(record, dict) or record.get("request_id") != request_id:
                return self._error("unavailable")
            status = record.get("status")
            if status not in {"accepted", "running", "completed", "failed", "uncertain"}:
                return self._error("unavailable")
            turn_id = record.get("turn_id")
            if status == "completed":
                reply = record.get("validated_reply")
                if not isinstance(turn_id, str) or not turn_id or not isinstance(reply, str) or not reply:
                    return self._error("unavailable")
                return self._json(200, {
                    "ok": True,
                    "device_id": binding["device_id"],
                    "request_id": request_id,
                    "turn_id": turn_id,
                    "status": status,
                    "character_id": record.get("character_id", ""),
                    "conversation_id": record.get("conversation_id", ""),
                    "validated_reply": reply,
                    "validation": str(record.get("validation") or ""),
                    "degraded": bool(record.get("degraded")),
                    "error_code": "",
                })
            reply = record.get("validated_reply")
            if reply not in ("", None):
                return self._error("unavailable")
            payload = {
                "device_id": binding["device_id"],
                "request_id": request_id,
                "turn_id": turn_id if isinstance(turn_id, str) else "",
                "status": status,
                "character_id": record.get("character_id", ""),
                "conversation_id": record.get("conversation_id", ""),
                "validated_reply": "",
                "validation": str(record.get("validation") or ""),
                "degraded": bool(record.get("degraded")),
                "error_code": str(record.get("error_code") or ""),
            }
            if status in {"accepted", "running"}:
                return self._json(202, {"ok": True, **payload})
            # failed / uncertain：409，客户端以原 request_id 查回，不得换新请求重发
            return self._json(409, {"ok": False, **payload})
        except PermissionError:
            return self._error("forbidden")
        except V3BusinessError as error:
            return self._error(error.code)
        except Exception:
            return self._error("unavailable")
