"""本机欧路助手的管道接口；没有账号凭证或工单数据经过此模块。"""
import json
import os
import re
import select
import subprocess
import threading
import time
from pathlib import Path


HELPER = Path(__file__).resolve().parent / "recite_helper/WorkdeskRecite.app/Contents/MacOS/WorkdeskRecite"
START_HELPER = frozenset(("connect", "configure"))
CONTROL = START_HELPER | {"reconnect", "resume", "studySettings"}
STUDY = frozenset(("next", "known", "unknown", "fuzzy", "mastered", "choice1", "choice2", "choice3", "choice4", "undo"))
ACTIONS = STUDY | {"pronounce"}
PHASES = frozenset(("idle", "configuring", "loading", "home", "question", "review", "done", "error", "attention", "settings"))
RECORDS = frozenset(("none", "pending", "saved", "unknown", "error"))
REVISION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
MAX_REPLY = 64 * 1024


def valid_action(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
        return False
    if payload["action"] in CONTROL:
        return set(payload) == {"action"}
    rev = payload.get("revision")
    return payload["action"] in ACTIONS and set(payload) == {"action", "revision"} and isinstance(rev, str) and bool(REVISION.fullmatch(rev))


def public_state(payload):
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise ValueError("invalid helper response")
    if payload.get("phase") not in PHASES or payload.get("record") not in RECORDS:
        raise ValueError("invalid helper state")
    fields = {"phase": 16, "record": 16, "revision": 36, "word": 400, "phonetic": 640,
              "meaning": 9600, "progress": 640, "message": 160}
    cleaned = {}
    for key, limit in fields.items():
        value = payload.get(key, "")
        cleaned[key] = value[:limit] if isinstance(value, str) else ""
    actions, choices = payload.get("actions", []), payload.get("choices", [])
    cleaned["actions"] = [v for v in actions if isinstance(v, str) and v in ACTIONS][:len(ACTIONS)] if isinstance(actions, list) else []
    cleaned["choices"] = [v[:2000] for v in choices[:4] if isinstance(v, str)] if isinstance(choices, list) else []
    return {"ok": True, "sessionOnly": payload.get("sessionOnly") is True,
            "resumeAvailable": payload.get("resumeAvailable") is True, **cleaned}


class ReciteBridge:
    def __init__(self, helper=HELPER):
        self.helper = helper
        self.worker = None
        self.lock = threading.Lock()

    def _stop(self):
        worker, self.worker = self.worker, None
        if worker is None:
            return
        if worker.poll() is None:
            try:
                worker.terminate()
                worker.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=0.4)
            except ProcessLookupError:
                pass
        worker.stdin.close()
        worker.stdout.close()

    def _exchange(self, command):
        self.worker.stdin.write(json.dumps(command, separators=(",", ":")).encode("ascii") + b"\n")
        fd = self.worker.stdout.fileno()
        deadline, buf = time.monotonic() + 9, bytearray()
        while len(buf) < MAX_REPLY:
            timeout = deadline - time.monotonic()
            if timeout <= 0 or not select.select([fd], [], [], timeout)[0]:
                raise TimeoutError
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf.extend(chunk)
            if buf.endswith(b"\n") and len(buf) <= MAX_REPLY:
                return public_state(json.loads(buf))
        raise ValueError("incomplete helper response")

    def request(self, command):
        action = command["action"]
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "error": "欧路正在处理上一项操作，请稍候"}, 409
        try:
            if self.worker is None or self.worker.poll() is not None:
                self._stop()
                if action not in START_HELPER:
                    idle = {"ok": True, "phase": "idle"}
                    if action in ("reconnect", "studySettings"):
                        idle["message"] = "请先点「连接欧路」"
                    return idle, 200
                self.worker = subprocess.Popen(
                    [str(self.helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, cwd=self.helper.parent,
                )
            return self._exchange(command), 200
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            try:
                self._stop()
            except (OSError, subprocess.SubprocessError):
                pass
            if action in STUDY:
                return {"ok": True, "phase": "error", "record": "unknown",
                        "message": "未能确认答题结果。请重新连接核对进度，不要重复提交。"}, 200
            return {"ok": True, "phase": "error", "message": "欧路连接助手暂不可用"}, 200
        finally:
            self.lock.release()


bridge = ReciteBridge()
