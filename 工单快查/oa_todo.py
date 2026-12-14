"""Read this user's pending workflows from the company OA portal.

Use a company-issued, user-bound read-only bearer from WORKDESK_OA_TODO_TOKEN
or the dedicated macOS Keychain item (service: KEYCHAIN_SERVICE, account:
KEYCHAIN_ACCOUNT). Do not use browser cookies or put a token in frontend code.
"""

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


UPSTREAM = "https://portal.ysservice.com.cn/todo-service/api/agencyTask"
KEYCHAIN_SERVICE = "com.yinchen.gongdan-kuaicha.oa-todo"
KEYCHAIN_ACCOUNT = "oa-read-only"
CN_TIME = dt.timezone(dt.timedelta(hours=8))
PAGE_SIZE = 50
MAX_ROWS = 500
MAX_BODY = 2 * 1024 * 1024
CACHE_SECONDS = 45
_cache = None
_lock = threading.Lock()


class OAError(Exception):
    def __init__(self, code, message, status):
        super().__init__(message)
        self.code = code
        self.status = status


def _authorization_error():
    return OAError("oa_auth_required", "OA 拒绝了当前接口授权，请检查授权是否有效。", 401)


def credential():
    value = os.environ.get("WORKDESK_OA_TODO_TOKEN", "")
    if not value and sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                 "-a", KEYCHAIN_ACCOUNT, "-w"],
                capture_output=True, text=True, check=False, timeout=5,
            )
            if result.returncode == 0:
                value = result.stdout
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            pass
    token = value.strip()
    if not token:
        raise OAError("oa_not_configured", "尚未配置当前账号的 OA 只读接口授权。", 503)
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,8192}", token):
        raise _authorization_error()
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_upstream_io = urllib.request.build_opener(_NoRedirect())


def _bad_response():
    return OAError("oa_bad_response", "OA 返回的待办数据不完整，请刷新重试。", 502)


def _unavailable():
    return OAError("oa_unreachable", "暂时无法连接 OA 待办接口，请检查网络后重试。", 502)


def _page(token, page, timeout):
    # Do not pass an employee code: the API derives it from its authenticated caller.
    query = urllib.parse.urlencode({"page": page, "pageSize": PAGE_SIZE})
    req = urllib.request.Request(
        f"{UPSTREAM}?{query}", method="GET",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with _upstream_io.open(req, timeout=timeout) as res:
            body = res.read(MAX_BODY + 1)
    except urllib.error.HTTPError as err:
        err.close()
        if err.code in (401, 403) or 300 <= err.code < 400:
            raise _authorization_error() from None
        raise _unavailable() from None
    except (OSError, http.client.HTTPException):
        raise _unavailable() from None
    if len(body) > MAX_BODY:
        raise _bad_response()
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise _bad_response() from None
    if not isinstance(payload, dict):
        raise _bad_response()
    if payload.get("error") in ("invalid_token", "unauthorized", "access_denied"):
        raise _authorization_error()
    if payload.get("success") is False or not isinstance(payload.get("rows"), list):
        raise _bad_response()
    total = payload.get("total")
    if isinstance(total, str) and re.fullmatch(r"[0-9]{1,12}", total):
        total = int(total)
    if type(total) is not int or not 0 <= total < 10**12:
        raise _bad_response()
    return payload["rows"], total


def _text(value, limit):
    if type(value) not in (str, int):
        return ""
    return str(value).strip()[:limit]


def _arrival(value):
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d", value):
        return ""
    try:
        when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=CN_TIME)
        return when.astimezone(CN_TIME).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        return ""


def normalize(row):
    if not isinstance(row, dict):
        raise _bad_response()
    number = _text(row.get("instanceId"), 100)
    title = _text(row.get("title"), 500)
    if not number and not title:
        raise _bad_response()
    return {
        "number": number,
        "title": title or "（无主题）",
        "type": _text(row.get("todoType"), 36),
        "sender": _text(row.get("owerName"), 100),
        "org": _text(row.get("orgName"), 160),
        "system": _text(row.get("systemName"), 50) or _text(row.get("systemCode"), 50),
        "arrivedAt": _arrival(row.get("taskArriveDate")),
    }


def _fetch(token):
    deadline = time.monotonic() + 18
    total = None
    rows, seen = [], set()
    for page in range(1, (MAX_ROWS + PAGE_SIZE - 1) // PAGE_SIZE + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _unavailable()
        batch, reported = _page(token, page, min(7.0, remaining))
        if total is None:
            total = reported
        if reported != total or len(batch) != min(PAGE_SIZE, total - len(rows)):
            raise _bad_response()
        for raw in batch:
            row = normalize(raw)
            task_id = _text(raw.get("id"), 100)
            if task_id:
                if task_id in seen:
                    raise _bad_response()
                seen.add(task_id)
            rows.append(row)
        if len(rows) >= min(total, MAX_ROWS):
            break
    return {
        "ok": True, "rows": rows[:MAX_ROWS], "total": total,
        "fetchedAt": dt.datetime.now(CN_TIME).isoformat(timespec="seconds"),
    }


def load(fresh=False):
    global _cache
    try:
        key_token = credential()
    except OAError:
        with _lock:
            _cache = None
        raise
    key = hashlib.sha256(key_token.encode("ascii")).digest()
    with _lock:
        now = time.monotonic()
        if not fresh and _cache and _cache[0] == key and now - _cache[1] < CACHE_SECONDS:
            return _cache[2]
        _cache = None
        payload = _fetch(key_token)
        _cache = (key, time.monotonic(), payload)
        return payload
