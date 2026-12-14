#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
工单快查 - 本地服务
提供网页静态文件 + 接口：
  GET  /api/ping     -> 检测服务是否可用 + 自动同步状态
  GET  /api/data     -> 返回最新 data.js 的 JSON（带版本号）
  GET  /api/report   -> 按需读取本组办理人数与工单数（今日 / 本周）
  GET  /api/report/tickets -> 按办理人分页读取已提交处理的工单摘要
  GET  /api/oa-todos -> 使用当前账号的只读授权查询 OA 流程中心待办
  GET  /api/history  -> 全库查询（关键词 + 状态 + 日期 + 分页）
  GET  /api/eudic    -> 本机欧路助手的当前词卡和学习状态
  GET  /api/att      -> 附件字节代理（只放行公司 OA 域名，给「复制问题」取图用）
  POST /api/sync     -> 立即同步一次，返回 {ok,msg}
  POST /api/eudic    -> 连接欧路、打开学习设置或操作原网页上的学习按钮（只接受同源 JSON）
  POST /api/open-workbuddy -> 唤起 WorkBuddy 窗口
  POST /api/open-codex     -> 打开 Codex，可预填新的未发送输入框
后台线程每 AUTO_MIN 分钟自动同步一次（0 = 关闭）。

安全边界（数据含手机号、部门，只给本机用）：
  - 只绑定 127.0.0.1，并校验 Host 头，挡 DNS rebinding
  - 静态文件走白名单，不提供目录浏览
  - 接口校验 Origin：跨站页面读不到数据，POST 也不能被第三方页面触发
"""
import http.server, socketserver, subprocess, sys, os, json, urllib.parse, urllib.request
import threading, time, datetime, mimetypes, re, signal
import oa_todo, recite_bridge

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = 8899
AUTO_MIN = 10          # 自动同步间隔（分钟），0 = 不自动同步
SYNCING = {"v": False}
SYNC_LOCK = threading.Lock()
SYNC_STATE = {"last": "", "checkedAt": "", "ok": None, "durationMs": None}
SYNC_STAGE_KEYS = ("changeProbe", "main", "attachments", "operations", "workflow", "ai", "related",
                   "preview", "write")
STATIC_FILES = {
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/data.js": ("data.js", "application/javascript; charset=utf-8"),
    "/app-v34.css": ("app-v34.css", "text/css; charset=utf-8"),
    "/eudic-review.js": ("eudic-review.js", "application/javascript; charset=utf-8"),
    "/oa-todo.js": ("oa-todo.js", "application/javascript; charset=utf-8"),
}
RECITE_ROUTE = "/api/eudic"
SNAPSHOT_PREFIX = "window.WORK_ORDER_DATA = "

# 「复制问题」用：附件代理的域名白名单（只允许公司 OA，避免变成任意 URL 代理）
ATT_HOST_SUFFIX = ("ysservice.com.cn", "cifi.com.cn")
MAX_ATT = 30 * 1024 * 1024

ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
ASK_APP_ROUTES = {
    "/api/open-workbuddy": ("WorkBuddy", "com.tencent.workbuddy.mac"),
    "/api/open-codex": ("Codex", "com.openai.codex"),
}
MAX_CODEX_PROMPT_BYTES = 32 * 1024
# 全库查询结果缓存：同一组条件 60 秒内直接复用（翻回上一页、来回切状态都能秒开）
HIST_CACHE = {}
HIST_LOCK = threading.Lock()
HIST_TTL = 60
HIST_MAX = 40
REPORT_ROUTES = {"/api/report", "/api/report/tickets"}
REPORT_CACHE = {}
REPORT_LOCK = threading.Lock()
REPORT_TTL = 60
REPORT_MAX = 48


def sync_marker(stdout, prefix):
    for line in reversed(stdout.splitlines()):
        if line.startswith(prefix):
            try:
                data = json.loads(line[len(prefix):])
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def sync_stage_metrics(stdout):
    stages = sync_marker(stdout, "SYNC_STAGE_MS ")
    return {k: stages[k] for k in SYNC_STAGE_KEYS if type(stages.get(k)) is int and stages[k] >= 0}


def sync_result_metrics(stdout):
    result = sync_marker(stdout, "SYNC_RESULT ")
    counts = ("added", "updated", "removed")
    if result.get("mode") not in ("full", "incremental") or any(
            type(result.get(k)) is not int or result[k] < 0 for k in counts):
        return {}
    return {"mode": result["mode"], **{k: result[k] for k in counts}}


def run_sync(source):
    """执行一次 sync.py；只在后台轮次做定期全量核对，同一时间只允许一个任务。"""
    if not SYNC_LOCK.acquire(blocking=False):
        return False, "已有同步任务正在运行，请稍候", "", None, {}
    started = time.monotonic()
    SYNCING["v"] = True
    ok, out, err, stages, result = False, "", "", {}, {}
    try:
        cmd = [sys.executable, os.path.join(BASE, "sync.py")]
        if source == "auto":
            cmd.append("--maintenance")
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=BASE, timeout=600)
        ok = r.returncode == 0
        stdout = r.stdout or ""
        stages = sync_stage_metrics(stdout)
        out, err = stdout.strip()[-1500:], (r.stderr or "").strip()[-800:]
        if ok:
            result = sync_result_metrics(stdout)
            with HIST_LOCK:
                HIST_CACHE.clear()
    except subprocess.TimeoutExpired:
        out = "同步超时（超过10分钟）"
    except Exception as e:
        ok, out = False, f"{type(e).__name__}: {e}"
    finally:
        duration_ms = round((time.monotonic() - started) * 1000)
        completed_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        SYNC_STATE.update(last=completed_at, ok=ok, durationMs=duration_ms)
        if ok:
            SYNC_STATE["checkedAt"] = completed_at
        SYNCING["v"] = False
        SYNC_LOCK.release()
    metrics = {"source": source, "ok": ok, "completedAt": completed_at,
               "durationMs": duration_ms, "stagesMs": stages, **result}
    print("[同步耗时] " + json.dumps(metrics, separators=(",", ":")), flush=True)
    return ok, out, err, duration_ms, {**result, "checkedAt": completed_at} if ok else {}


def auto_loop():
    """后台定时同步：启动后等 20 秒再跑第一轮，之后每 AUTO_MIN 分钟。"""
    time.sleep(20)
    while True:
        if AUTO_MIN > 0:
            ok, _, _, _, _ = run_sync("auto")
            print(f"[自动同步] {'成功' if ok else '未完成'} {datetime.datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
        time.sleep(max(60, AUTO_MIN * 60) if AUTO_MIN > 0 else 3600)


def warmup():
    """预热全库查询：编译一次大 SQL 的执行计划、建立 MCP 连接，避免第一次点击等十几秒。"""
    try:
        import sync as _sync
        _sync.collect("w.WORKORDER_NUMBER = '0'", top=1, with_preview=False)
        print("[预热] 全库查询已就绪", flush=True)
    except Exception as e:
        print(f"[预热] 失败（不影响使用）：{e}", flush=True)


def snapshot_version(f):
    info = os.fstat(f.fileno())
    return f"{info.st_ino:x}-{info.st_mtime_ns:x}-{info.st_size:x}"


def snapshot_meta():
    """探测接口只读取元信息；没有新版本时浏览器不必重拉整份快照。"""
    try:
        with open(os.path.join(BASE, "data.js"), encoding="utf-8") as f:
            revision = snapshot_version(f)
            first = f.read(256)
        if not first.startswith(SNAPSHOT_PREFIX):
            return {"dataVersion": "", "syncTime": ""}
        match = re.search(r'"syncTime"\s*:\s*"([^"]+)"', first)
        return {"dataVersion": revision, "syncTime": match[1] if match else ""}
    except (OSError, UnicodeError):
        return {"dataVersion": "", "syncTime": ""}


# ---------- 附件代理 / 截图落盘 ----------
def att_url_ok(url):
    """只允许公司 OA 域名，挡掉把本服务当任意 URL 代理用的可能。"""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    h = (p.hostname or "").lower()
    return any(h == s or h.endswith("." + s) for s in ATT_HOST_SUFFIX)


def sniff_type(data, url=""):
    """OA 下载接口一律返回 application/x-msdownload，靠魔数把真实类型认回来。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    if data[:4] == b"%PDF":
        return "application/pdf"
    if data[:4] == b"PK\x03\x04":
        return "application/zip"
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    return mimetypes.types_map.get(ext, "application/octet-stream")


def fetch_bytes(url, limit=MAX_ATT, timeout=30):
    """下载附件字节，返回 (data, content_type, final_url)；跟随重定向后重新校验域名。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "Accept": "*/*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        final = r.geturl() or url
        if not att_url_ok(final):
            raise ValueError("重定向到了不可信域名")
        data = r.read(limit + 1)
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if len(data) > limit:
        raise ValueError("文件超过 30MB")
    if not data:
        raise ValueError("空文件")
    if ctype in ("", "application/octet-stream", "application/x-msdownload", "binary/octet-stream"):
        ctype = sniff_type(data, final)
    return data, ctype, final





class Handler(http.server.SimpleHTTPRequestHandler):
    server_version = "GongdanLocal/2.0"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=BASE, **kw)

    # ---------- 安全校验 ----------
    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return host in ALLOWED_HOSTS

    def _origin(self):
        return self.headers.get("Origin")

    def _origin_ok(self, allow_null=False):
        """没有 Origin（同源导航、curl）= 放行；有 Origin 必须在白名单里。"""
        o = self._origin()
        if not o:
            return True
        if o in ALLOWED_ORIGINS:
            return True
        return allow_null and o == "null"

    def _cors(self, allow_null=False):
        o = self._origin()
        if o and self._origin_ok(allow_null):
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Vary", "Origin")

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def do_OPTIONS(self):
        if not (self._host_ok() and self._origin_ok()):
            return self._json({"ok": False, "error": "forbidden"}, 403)
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _json(self, obj, status=200, allow_null=False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self._cors(allow_null)
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, fname, ctype):
        path = os.path.join(BASE, fname)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self._json({"ok": False, "error": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- 路由 ----------
    def do_GET(self):
        if not self._host_ok():
            return self._json({"ok": False, "error": "invalid host"}, 403)
        path = urllib.parse.urlparse(self.path).path

        if path == RECITE_ROUTE:
            return self._eudic()

        if path == "/api/oa-todos":
            return self._oa_todos()

        if path == "/api/ping":
            # file:// 双击打开时 Origin 为 null，只放行这个「服务是否在跑」的探测
            if not self._origin_ok(allow_null=True):
                return self._json({"ok": False, "error": "forbidden"}, 403)
            return self._json({
                "ok": True, "service": "gongdan-fast-query",
                "auto": AUTO_MIN, "autoLast": SYNC_STATE["last"],
                "autoOk": SYNC_STATE["ok"], "checkedAt": SYNC_STATE["checkedAt"], "syncing": SYNCING["v"],
                "syncDurationMs": SYNC_STATE["durationMs"],
                **snapshot_meta(),
            }, allow_null=True)

        if (path in ("/api/data", "/api/history", "/api/att") or path in REPORT_ROUTES) and not self._origin_ok():
            return self._json({"ok": False, "error": "forbidden"}, 403)

        if path == "/api/att":
            return self._att()

        if path == "/api/history":
            return self._history()

        if path in REPORT_ROUTES:
            if (self.headers.get("Sec-Fetch-Site") or "").lower() not in ("", "same-origin", "none"):
                return self._json({"ok": False, "error": "forbidden"}, 403)
            return self._report(path.endswith("/tickets"))

        if path == "/api/data":
            try:
                with open(os.path.join(BASE, "data.js"), encoding="utf-8") as f:
                    revision = snapshot_version(f)
                    txt = f.read()
                if not txt.startswith(SNAPSHOT_PREFIX):
                    raise ValueError("invalid snapshot prefix")
                payload = json.loads(txt[len(SNAPSHOT_PREFIX):].rstrip().removesuffix(";"))
                if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list) or not payload.get("syncTime"):
                    raise ValueError("invalid snapshot structure")
                payload.pop("_sync", None)
                payload["dataVersion"] = revision
                return self._json(payload)
            except (OSError, ValueError):
                return self._json({"ok": False, "error": "本地快照不可读，请稍后重试"}, 500)

        # 静态：白名单 + 根路径
        if path == "/":
            path = "/index.html"
        if path in STATIC_FILES:
            return self._send_static(*STATIC_FILES[path])
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        return self._json({"ok": False, "error": "not found"}, 404)

    def _oa_todos(self):
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if not self._origin_ok() or site not in ("", "same-origin", "none"):
            return self._json({"ok": False, "error": "forbidden"}, 403)
        query = urllib.parse.urlparse(self.path).query
        if query not in ("", "fresh=0", "fresh=1"):
            return self._json({"ok": False, "error": "无效的待办查询参数"}, 400)
        try:
            payload = oa_todo.load(fresh=query == "fresh=1")
        except oa_todo.OAError as err:
            return self._json({"ok": False, "code": err.code, "error": str(err)}, err.status)
        return self._json(payload)

    def _eudic(self, write=False):
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if not self._origin_ok() or site not in ("", "same-origin", "none"):
            return self._json({"ok": False, "error": "forbidden"}, 403)
        if urllib.parse.urlparse(self.path).query:
            return self._json({"ok": False, "error": "无效的欧路操作"}, 400)
        command = {"action": "state"}
        if write:
            if self._origin() != f"http://{self.headers.get('Host', '').lower()}":
                return self._json({"ok": False, "error": "forbidden"}, 403)
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                return self._json({"ok": False, "error": "需要 JSON 请求"}, 415)
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,3}", length) or not 0 < int(length) <= 512:
                return self._json({"ok": False, "error": "无效的请求大小"}, 400)
            try:
                command = json.loads(self.rfile.read(int(length)))
            except ValueError:
                return self._json({"ok": False, "error": "无效的欧路操作"}, 400)
            if not recite_bridge.valid_action(command):
                return self._json({"ok": False, "error": "无效的欧路操作"}, 400)
        payload, status = recite_bridge.bridge.request(command)
        return self._json(payload, status)

    def _report(self, details):
        import team_report as report

        params = {"period", "fresh"} | ({"member", "offset"} if details else set())
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True, max_num_fields=4)
            if set(qs) - params or any(len(values) != 1 for values in qs.values()):
                raise ValueError
            period, fresh = qs.get("period", ["day"])[0], qs.get("fresh", ["0"])[0]
            member, page = qs.get("member", [""])[0], qs.get("offset", ["0"])[0]
            if fresh not in ("0", "1") or not re.fullmatch(r"[0-9]{1,5}", page):
                raise ValueError
            offset = int(page)
            if details and (not report.MEMBER_ID.fullmatch(member) or offset > 10000):
                raise ValueError
            start, end = report.window(period)
        except ValueError:
            return self._json({"ok": False, "error": "报表周期、办理人或页码无效"}, 400)

        now = time.monotonic()
        key = (period, start, end, member, offset)
        with REPORT_LOCK:
            cached = REPORT_CACHE.get(key)
        if fresh != "1" and cached and now - cached[0] < REPORT_TTL:
            return self._json(cached[1])

        try:
            connection = report.sync.get_config()
            data = (report.fetch_tickets(connection, start, end, member, offset) if details
                    else report.fetch_overview(connection, start, end))
            payload = {"ok": True, "team": report.TEAM, "period": period, "from": start.isoformat(),
                       "through": (end - datetime.timedelta(days=1)).isoformat(),
                       "updatedAt": datetime.datetime.now(report.OA_TZ).strftime("%Y-%m-%d %H:%M:%S"), **data}
        except Exception as e:
            print(f"[团队办理] 查询失败：{type(e).__name__}", flush=True)
            return self._json({"ok": False, "error": "暂时无法读取团队办理记录，请稍后重试"}, 502)
        with REPORT_LOCK:
            REPORT_CACHE[key] = (time.monotonic(), payload)
            if len(REPORT_CACHE) > REPORT_MAX:
                REPORT_CACHE.pop(min(REPORT_CACHE, key=lambda k: REPORT_CACHE[k][0]), None)
        return self._json(payload)

    def _att(self):
        """附件字节代理：/api/att?u=<urlencoded OA 下载地址>"""
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        raw = (qs.get("u") or [""])[0]
        if not raw:
            return self._json({"ok": False, "error": "missing u"}, 400)
        url = urllib.parse.unquote(raw)
        if not att_url_ok(url):
            return self._json({"ok": False, "error": "host not allowed"}, 403)
        try:
            data, ctype, final = fetch_bytes(url)
        except Exception as e:
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 502)
        name = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(final).path)) or "attachment"
        if not os.path.splitext(name)[1]:
            name += mimetypes.guess_extension(ctype) or ""
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=1800")
        self.send_header("Content-Disposition",
                         "inline; filename*=UTF-8''" + urllib.parse.quote(name))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _open_ask_app(self, name, bundle_id, url=None):
        """只使用固定应用和本地官方入口；不向任一会话发送消息。"""
        try:
            if os.name == "nt":
                # Windows：用系统默认方式打开 URL（如 codex:// 链接）
                if url is not None:
                    os.startfile(url)
                else:
                    return self._json({"ok": False, "error": f"Windows 上请手动打开 {name}"}, 500)
            else:
                args = ["/usr/bin/open", "-b", bundle_id]
                if url is not None:
                    args.append(url)
                subprocess.run(args, check=True, capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            return self._json({"ok": False, "error": f"未能打开 {name}，请手动打开"}, 500)
        return self._json({"ok": True})

    def _open_codex(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._json({"ok": False, "error": "无效的正文长度"}, 400)
        if size == 0:
            return self._open_ask_app(*ASK_APP_ROUTES["/api/open-codex"])
        if not 0 < size <= MAX_CODEX_PROMPT_BYTES * 2:
            return self._json({"ok": False, "error": "工单正文过长，无法预填 Codex"}, 413)
        if self.headers.get_content_type() != "application/json":
            return self._json({"ok": False, "error": "无效的正文格式"}, 415)
        try:
            body = json.loads(self.rfile.read(size))
            prompt = body.get("prompt") if isinstance(body, dict) else None
            if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt:
                raise ValueError("invalid prompt")
            if len(prompt.encode("utf-8")) > MAX_CODEX_PROMPT_BYTES:
                return self._json({"ok": False, "error": "工单正文过长，无法预填 Codex"}, 413)
            # prompt 参数仅预填新对话的输入框。不要用 CLI 或任何会发出消息的命令。
            url = "codex://threads/new?prompt=" + urllib.parse.quote(prompt, safe="")
        except (ValueError, OSError):
            return self._json({"ok": False, "error": "无效的工单正文"}, 400)
        return self._open_ask_app(*ASK_APP_ROUTES["/api/open-codex"], url)

    def _history(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

        def one(k, d=""):
            return (qs.get(k, [d])[0] or "").strip()

        q = one("q")
        state, dfrom, dto = one("state"), one("from"), one("to")
        try:
            limit = max(1, min(100, int(one("limit", "50"))))
        except Exception:
            limit = 50
        try:
            offset = max(0, int(one("offset", "0")))
        except Exception:
            offset = 0
        if not q:
            return self._json({"ok": False, "error": "请输入工单号 / 姓名 / 电话 / 关键字"}, 400)
        if len(q) > 160:
            return self._json({"ok": False, "error": "关键词过长，请缩短至 160 字以内"}, 400)

        key = (q, state, dfrom, dto, offset, limit)
        now = time.monotonic()
        with HIST_LOCK:
            for k in [k for k, v in HIST_CACHE.items() if now - v[0] > HIST_TTL]:
                HIST_CACHE.pop(k, None)
            cached = HIST_CACHE.get(key)
        if cached:
            data = dict(cached[1])
            data["cached"] = True
            return self._json(data)

        try:
            import sync as _sync
            t0 = time.time()
            orders, has_more = _sync.search_orders(
                q, limit=limit, offset=offset, state=state, date_from=dfrom, date_to=dto)
            resp = {
                "ok": True, "q": q, "count": len(orders), "orders": orders,
                "hasMore": bool(has_more), "offset": offset, "limit": limit,
                "nextOffset": offset + len(orders) if has_more else None,
                "filters": {"state": state, "from": dfrom, "to": dto},
                "ms": int((time.time() - t0) * 1000), "cached": False,
            }
            with HIST_LOCK:
                HIST_CACHE[key] = (time.monotonic(), resp)
                if len(HIST_CACHE) > HIST_MAX:
                    oldest = min(HIST_CACHE, key=lambda k: HIST_CACHE[k][0])
                    HIST_CACHE.pop(oldest, None)
            return self._json(resp)
        except Exception as e:
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        if not self._host_ok():
            return self._json({"ok": False, "error": "invalid host"}, 403)
        path = urllib.parse.urlparse(self.path).path
        if path == RECITE_ROUTE:
            return self._eudic(write=True)
        if path == "/api/sync" or path in ASK_APP_ROUTES:
            # 只接受本页面发起的请求：跨站表单（无 Origin 但有 Sec-Fetch-Site: cross-site）也会被挡
            site = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if not self._origin_ok() or site not in ("", "same-origin", "none"):
                return self._json({"ok": False, "error": "forbidden"}, 403)
            if path == "/api/open-codex":
                return self._open_codex()
            if path in ASK_APP_ROUTES:
                return self._open_ask_app(*ASK_APP_ROUTES[path])
            ok, out, err, duration_ms, result = run_sync("manual")
            if not ok and (out.startswith("已有同步任务") or out.startswith("同步超时")):
                return self._json({"ok": False, "error": out}, 409 if out.startswith("已有") else 504)
            if not ok:
                print(f"[手动同步] 失败：{err or out}", flush=True)
                return self._json({"ok": False, "error": "无法从 OA 同步，已保留上次快照"}, 502)
            return self._json({"ok": True, "durationMs": duration_ms, **result, **snapshot_meta()})
        self._json({"ok": False, "error": "not found"}, 404)

    def log_message(self, fmt, *args):
        pass  # 静默，不刷屏


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    # 留痕：进程被外部结束（SIGTERM/SIGINT/SIGHUP）时写一行日志，便于事后判断
    # 是「被谁杀的」。SIGKILL 抓不到，只能靠 launchd 的 exited due to SIGKILL 记录。
    def _on_signal(signum, frame):
        print(f"[退出] {time.strftime('%Y-%m-%d %H:%M:%S')} 收到 {signal.Signals(signum).name}，被外部要求结束", flush=True)
        os._exit(0)
    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, _on_signal)
        except (ValueError, OSError):
            pass

    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"端口 {PORT} 已被占用，可能服务已在运行。请直接打开 http://127.0.0.1:{PORT}/index.html")
        sys.exit(1)
    if AUTO_MIN > 0:
        threading.Thread(target=auto_loop, daemon=True).start()
        print(f"自动同步已开启：每 {AUTO_MIN} 分钟一次", flush=True)
    threading.Thread(target=warmup, daemon=True).start()
    print(f"工单快查服务已启动：http://127.0.0.1:{PORT}/index.html（pid={os.getpid()}，父进程={os.getppid()}）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
