#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
工单快查 - 一键同步脚本
从 OA 工单库拉取与尹陈相关的工单（提交的+受理的），含附件、AI答复，生成 data.js 供网页读取。
在公司内网环境下运行（因为工单库在内网 10.196.17.128）。
"""
import json, urllib.request, urllib.parse, datetime, sys, os, hashlib, re, tempfile, time
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def _resolve_mcp_config():
    # 优先环境变量；其次脚本同目录的 mcp.json（迁移包已随附）；最后按平台默认位置
    env = os.environ.get("GONGDAN_MCP_CONFIG", "").strip()
    if env and os.path.isfile(env):
        return env
    local = os.path.join(BASE_DIR, "mcp.json")
    if os.path.isfile(local):
        return local
    return os.path.join(os.path.expanduser("~"), ".workbuddy", "mcp.json")

MCP_CONFIG = _resolve_mcp_config()
OUT_JS = os.path.join(BASE_DIR, "data.js")
SNAPSHOT_PREFIX = "window.WORK_ORDER_DATA = "
LINKS_JSON = os.path.join(BASE_DIR, "links.json")  # 手动补充的附件预览链接
PREVIEW_CACHE = os.path.join(BASE_DIR, "preview_cache.json")  # 附件预览链接缓存（按 path）
ME = "000230551"  # 尹陈的用户ID
ME_NAME = "尹陈"  # OA 转交操作记录中使用的接收人姓名

# 附件真实下载地址（免登录、公网可达，实测返回真文件）
FILEDOWN_BASE = "https://support.ysservice.com.cn"
FILEDOWN_PATH = "/info/attachment/fileDown"
# 永中文档在线转换：把 fileDown 链接转成可内联预览的链接（实测 0.2s/个）
YOZO_ONLINEFILE = "https://oadoc.ysservice.com.cn/dcs.web/onlinefile"
# OA 工单页（JeeSite）。查看页只读；办理页是 edit，必须带流程任务参数 + isTodo=1。
# 参数里的 id 是 T_WORKORDER.ID（32位UUID），不是工单号。
OA_BASE = "https://support.ysservice.com.cn/info/workorder"
OA_VIEW_URL = OA_BASE + "/view?id="
OA_EDIT_URL = OA_BASE + "/edit"

STATE = {"0": "草稿/新建", "1": "受理中", "2": "待反馈", "3": "已评价"}
SOURCE = {"3": "工单系统", "4": "钉钉", "5": "门户", "6": "客服系统"}
QTYPE = {"1": "业务咨询", "2": "操作咨询", "3": "系统问题", "4": "权限", "5": "新需求", "6": "数据问题", "8": "基础配置", "9": "接口问题", "10": "硬件问题", "11": "网络问题"}
SAT = {"1": "非常不满意", "2": "不满意", "3": "一般", "4": "满意", "5": "非常满意"}

# 与我相关的工单（提交的 / 受理的 / 咨询人是我 / 我建的）
ME_WHERE = f"""w.ACCEPT_USER = '{ME}' OR w.REAL_ACCEPT_USER = '{ME}'
   OR w.CONSULT_USER = '{ME}' OR w.CREATE_BY = '{ME}'"""
ORDER_NEWEST = "COALESCE(w.CONSULT_TIME, w.CREATE_DATE) DESC, w.ID DESC"
MCP_ROW_LIMIT = 200
SNAPSHOT_PAGE_SIZE = MCP_ROW_LIMIT - 1
SNAPSHOT_QUERY_WORKERS = 2  # 控制上游并发，优先通过减少来回查询提速
SNAPSHOT_BATCH_SIZES = {"attachments": 128, "operations": 40, "workflow": 160, "ai": 160}
HISTORY_BATCH_SIZES = {"attachments": 40, "operations": 25, "workflow": 60, "ai": 60}
SYNC_INDEX_VERSION = 3  # 首次同步重读旧快照，恢复被压平的操作记录换行
FULL_SYNC_INTERVAL = 60 * 60  # 后台定期核对不一定会推动主表更新时间的关联数据
PERSON_ROLES = ("CONSULT_USER", "INTRODUCE_USER", "ACCEPT_USER", "REAL_ACCEPT_USER", "CREATE_BY")

# 轻量变更索引：只返回标识、短签名和当天转入时间，不回传附件或操作记录正文。
# 流程任务和 AI 答复能单独变化，因此各自比较数量和签名（包括删除）。
# OA 运行在 SQL Server 2014；使用其支持的函数，状态和毫秒更新时间单独比较。
SQL_SYNC_INDEX = """
SELECT TOP <<LIMIT>> w.ID, w.WORKORDER_NUMBER,
 CONVERT(varchar(23), w.UPDATE_DATE, 121) AS changed,
 w.WORKORDER_STATE AS state,
 BINARY_CHECKSUM(w.WORKORDER_TITLE, w.QUESTION_SOURCE, w.QUESTION_TYPE, w.CONSULT_TIME,
  w.CREATE_DATE, w.ACCEPT_TIME, w.FINISH_TIME, w.ACCEPT_USER, w.REAL_ACCEPT_USER,
  w.CONSULT_USER, w.CREATE_BY, w.INTRODUCE_USER, w.IS_SOLVE,
  w.OVERALL_SATISFACTION_LEVEL, w.PROCESS_ID, w.BELONG_SYSTEM) AS main_revision,
 BINARY_CHECKSUM(CONVERT(varbinary(max), w.WORKORDER_CONTENT),
  CONVERT(varbinary(max), w.PROBLEM_ANALYSIS), CONVERT(varbinary(max), w.TOTAL_SOLUTION),
  DATALENGTH(w.WORKORDER_CONTENT), DATALENGTH(w.PROBLEM_ANALYSIS), DATALENGTH(w.TOTAL_SOLUTION)) AS body_revision,
 wt.n AS workflow_count, wt.revision AS workflow_revision,
 ar.n AS ai_count, ar.revision AS ai_revision
FROM dbo.T_WORKORDER w
OUTER APPLY (
 SELECT COUNT(*) AS n, CHECKSUM_AGG(BINARY_CHECKSUM(t.ID_, t.REV_, t.NAME_, t.TASK_DEF_KEY_,
  t.PROC_INST_ID_, t.PROC_DEF_ID_, t.ASSIGNEE_)) AS revision
 FROM dbo.ACT_RU_TASK t WHERE t.PROC_INST_ID_ = w.PROCESS_ID
) wt
OUTER APPLY (
 SELECT COUNT(*) AS n, CHECKSUM_AGG(BINARY_CHECKSUM(a.id, a.system_name, a.ai_success,
  a.ai_reply_count, CONVERT(varbinary(max), a.ai_last_reply), DATALENGTH(a.ai_last_reply))) AS revision
 FROM dbo.T_WORKORDER_AI_ANSWER_RECORD a WHERE a.workorder_number = w.WORKORDER_NUMBER
) ar
WHERE (<<ME>>) AND w.WORKORDER_NUMBER <> '' <<AFTER>>
ORDER BY w.ID
"""
SYNC_INDEX_FIELDS = (
    "WORKORDER_NUMBER", "changed", "state", "main_revision", "body_revision",
    "workflow_count", "workflow_revision", "ai_count", "ai_revision",
)
RECEIPT_MARK_FIELD = len(SYNC_INDEX_FIELDS)  # 收到时间附加到同步标记，不参与主表索引查询

# 主表。<<TOP>> / <<WHERE>> / <<ORDER>> 为占位，「我的工单」和「全库查询」共用同一套字段口径
SQL_MAIN_TMPL = f"""
SELECT <<TOP>>w.ID, w.WORKORDER_NUMBER, w.WORKORDER_TITLE, w.QUESTION_SOURCE, w.QUESTION_TYPE,
 w.WORKORDER_STATE, w.CREATE_DATE, w.CONSULT_TIME, w.ACCEPT_TIME, w.FINISH_TIME,
 w.WORKORDER_CONTENT, w.PROBLEM_ANALYSIS, w.TOTAL_SOLUTION,
 w.IS_SOLVE, w.OVERALL_SATISFACTION_LEVEL,
 ISNULL(wc.NAME,'') AS SERVICE_DIR,
 w.ACCEPT_USER, w.REAL_ACCEPT_USER, w.CONSULT_USER, w.CREATE_BY,
 ISNULL(u_i.name, w.INTRODUCE_USER) AS INTRODUCE_NAME, ISNULL(u_i.BELONGDEPARTMENT, '') AS INTRODUCE_DEPT,
 ISNULL(u_i.login_name,'') AS INTRODUCE_ACCOUNT, ISNULL(u_i.DUTYNAME,'') AS INTRODUCE_DUTY,
 ISNULL(u_i.USERORGNAMEFULLPATH,'') AS INTRODUCE_ORG, ISNULL(u_i.position,'') AS INTRODUCE_POSITION,
 ISNULL(u_i.mobile,'') AS INTRODUCE_MOBILE, ISNULL(u_i.phone,'') AS INTRODUCE_PHONE,
 ISNULL(u_c.name, w.CONSULT_USER) AS CONSULT_NAME, ISNULL(u_c.BELONGDEPARTMENT, '') AS CONSULT_DEPT,
 ISNULL(u_c.login_name,'') AS CONSULT_ACCOUNT, ISNULL(u_c.DUTYNAME,'') AS CONSULT_DUTY,
 ISNULL(u_c.USERORGNAMEFULLPATH,'') AS CONSULT_ORG, ISNULL(u_c.position,'') AS CONSULT_POSITION,
 ISNULL(u_c.mobile,'') AS CONSULT_MOBILE, ISNULL(u_c.phone,'') AS CONSULT_PHONE,
 ISNULL(u_a.name, w.ACCEPT_USER) AS ACCEPT_NAME, ISNULL(u_a.BELONGDEPARTMENT, '') AS ACCEPT_DEPT,
 ISNULL(u_a.login_name,'') AS ACCEPT_ACCOUNT, ISNULL(u_a.DUTYNAME,'') AS ACCEPT_DUTY,
 ISNULL(u_a.USERORGNAMEFULLPATH,'') AS ACCEPT_ORG, ISNULL(u_a.position,'') AS ACCEPT_POSITION,
 ISNULL(u_a.mobile,'') AS ACCEPT_MOBILE, ISNULL(u_a.phone,'') AS ACCEPT_PHONE
FROM dbo.T_WORKORDER w
LEFT JOIN dbo.[T_WORKORDER_CATEGORY ] wc ON wc.ID = w.BELONG_SYSTEM
LEFT JOIN dbo.sys_user u_i ON w.INTRODUCE_USER = u_i.id
LEFT JOIN dbo.sys_user u_c ON w.CONSULT_USER = u_c.id
LEFT JOIN dbo.sys_user u_a ON w.ACCEPT_USER = u_a.id
WHERE <<WHERE>>
<<ORDER>>
"""

SQL_ATT_TMPL = """
SELECT a.BUSINESS_ID, a.ID, a.ATTACHMENT_NAME, a.ATTACHMENT_PATH, a.ATTACHMENT_TYPE,
 CAST(ISNULL(a.ATTACHMENT_SIZE,0) AS VARCHAR(20)) AS SZ, ISNULL(a.ONLINE_ATTACHMENT_PATH,'') AS ONLINE_PATH,
 CONVERT(VARCHAR(19), a.CREATE_DATE, 120) AS C_TIME,
 CASE WHEN a.BUSINESS_ID LIKE '%edit' THEN 'answer' ELSE 'ask' END AS ROLE
FROM dbo.T_ATTACHMENT a
WHERE a.BUSINESS_ID IN (<<IDS>>) AND a.DEL_FLAG = '0'
 AND a.BUSINESS_NAME IN ('T_WORKORDER','t_common_question')
"""
# 附件分两侧存：提问时上传的挂 BUSINESS_ID = 工单ID（T_WORKORDER）；
# 受理人处理时上传的挂 BUSINESS_ID = 工单ID + 'edit'（BUSINESS_NAME 可能是 t_common_question）。
# 以前只取 plain，所以「解决人的附件」在页面上看不到。

SQL_AI_TMPL = """
SELECT a.workorder_number, a.system_name, a.ai_success, a.ai_reply_count, a.ai_last_reply
FROM dbo.T_WORKORDER_AI_ANSWER_RECORD a
WHERE a.workorder_number IN (<<NUMS>>)
"""

# 操作记录（OA 详情页最下面那块「序号 / 处理时间 / 操作人 / 部门 / 操作内容」）
# OPERATE_USER = '0' 表示系统自动动作（指定受理人等）；OPERATE_OFFICE 是部门编码，
# 部门全路径要 join sys_office.ORGNAMEFULLPATH，短名用 sys_office.name。
SQL_OPREC_TMPL = """
SELECT r.ID, r.WORKORDER_ID, r.OPERATE_USER,
 ISNULL(u.name, '') AS ONAME,
 ISNULL(o.name, '') AS ODEPT,
 ISNULL(o.ORGNAMEFULLPATH, '') AS ODEPT_PATH,
 CONVERT(VARCHAR(19), r.OPERATE_TIME, 120) AS T,
 ISNULL(r.OPERATE_CONTENT, '') AS CONTENT
FROM dbo.T_WORKORDER_OPERATE_RECORD r
LEFT JOIN dbo.sys_user u ON u.id = r.OPERATE_USER
LEFT JOIN dbo.sys_office o ON o.id = r.OPERATE_OFFICE
WHERE r.WORKORDER_ID IN (<<IDS>>)
ORDER BY r.OPERATE_TIME DESC
"""

# 当前流程任务：OA 详情页只有拿到 act.taskId 才会渲染「提交 / 转交」等办理按钮，
# 否则就是截图里那个只读的「工单信息查看」。T_WORKORDER.PROCESS_ID = ACT_RU_TASK.PROC_INST_ID_
SQL_TASK_TMPL = """
SELECT w.WORKORDER_NUMBER, t.ID_ AS TASK_ID, t.NAME_ AS TASK_NAME,
 t.TASK_DEF_KEY_ AS TASK_KEY, t.PROC_INST_ID_ AS PROC_INS_ID, t.PROC_DEF_ID_ AS PROC_DEF_ID,
 t.ASSIGNEE_ AS ASSIGNEE
FROM dbo.T_WORKORDER w
JOIN dbo.ACT_RU_TASK t ON t.PROC_INST_ID_ = w.PROCESS_ID
WHERE <<WHERE>>
"""


def sql_nums(nums):
    """拼 IN 列表（字符串转义）"""
    return ",".join("'" + str(n).replace("'", "''") + "'" for n in nums)


def main_sql(where, order_by="", top=None, offset=None, page_size=50):
    """拼主查询。offset 不为 None 时走 OFFSET/FETCH（真正的分页），否则可用 TOP。
    分页时排序必须稳定，否则翻页会出现重复/漏单，所以默认带上 w.ID 兜底。"""
    if offset is not None:
        order = order_by or ORDER_NEWEST
        if "w.ID" not in order:
            order += ", w.ID DESC"
        return (SQL_MAIN_TMPL
                .replace("<<TOP>>", "")
                .replace("<<WHERE>>", where)
                .replace("<<ORDER>>", f"ORDER BY {order} OFFSET {int(offset)} ROWS FETCH NEXT {int(page_size)} ROWS ONLY"))
    return (SQL_MAIN_TMPL
            .replace("<<TOP>>", f"TOP {int(top)} " if top else "")
            .replace("<<WHERE>>", where)
            .replace("<<ORDER>>", f"ORDER BY {order_by}" if order_by else ""))


def nums_sql(tmpl, nums):
    """把模板里的 <<WHERE>> / <<NUMS>> 换成「工单号 IN (...)」"""
    inlist = sql_nums(nums)
    return tmpl.replace("<<NUMS>>", inlist).replace("<<WHERE>>", f"w.WORKORDER_NUMBER IN ({inlist})")


def ids_sql(ids):
    """附件按 BUSINESS_ID 一次取回：比按工单号做 50 次相关子查询快 6 倍"""
    return ",".join("'" + str(i).replace("'", "''") + "'" for i in ids)

def get_config():
    with open(MCP_CONFIG, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    srv = cfg["mcpServers"]["it-ticket-db"]
    return srv["url"], srv["headers"]["Authorization"]

def call_tool(url, token, sql):
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "run_query", "arguments": {"sql": sql}},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "Authorization": token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode("utf-8")
    # 解析 SSE: 找 data: 开头的行
    for line in raw.splitlines():
        if line.startswith("data:"):
            msg = json.loads(line[5:].strip())
            if "result" in msg:
                sc = msg["result"].get("structuredContent")
                if sc:
                    return sc
                txt = msg["result"]["content"][0]["text"]
                return json.loads(txt)
    raise RuntimeError("未从 MCP 响应中解析出数据")

def to_records(result):
    cols = result["columns"]
    return [dict(zip(cols, r)) for r in result["rows"]]

def fmt(s):
    return s.replace("T", " ")[:19] if s else ""

def filedown_url(path):
    """构造附件的真实下载地址：{OA}/info/attachment/fileDown?path=<URL编码路径>"""
    if not path:
        return ""
    return FILEDOWN_BASE + FILEDOWN_PATH + "?path=" + urllib.parse.quote(path, safe="")

def oa_edit_url(wid, task):
    """OA 办理页（可提交/转交）。参数与从「待办报事」点进来时完全一致。"""
    q = [
        ("act.taskId", task.get("id", "")),
        ("act.taskName", task.get("name", "")),
        ("act.taskDefKey", task.get("key", "")),
        ("act.procInsId", task.get("procIns", "")),
        ("act.procDefId", task.get("procDef", "")),
        ("act.status", ""),
        ("id", wid or ""),
        ("isTodo", "1"),
    ]
    return OA_EDIT_URL + "?" + urllib.parse.urlencode(q)

def load_cache():
    try:
        with open(PREVIEW_CACHE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def write_atomic(path, content):
    """新快照写完整后再发布；读请求只能看到旧版或新版。"""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path) or ".",
                                         prefix=f".{os.path.basename(path)}.", delete=False) as f:
            tmp = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp:
            os.unlink(tmp)


def save_cache(cache):
    try:
        write_atomic(PREVIEW_CACHE, json.dumps(cache, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"  [警告] 预览缓存写入失败: {e}", flush=True)

def gen_preview(path):
    """用 fileDown 链接调永中 onlinefile 生成在线预览链接；失败返回空串。"""
    src = filedown_url(path)
    if not src:
        return ""
    payload = urllib.parse.urlencode({"downloadUrl": src, "convertType": "23"}).encode("utf-8")
    try:
        req = urllib.request.Request(YOZO_ONLINEFILE, data=payload, method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Mozilla/5.0",
        })
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("result") == 0 and data.get("data"):
            return data["data"][0]
    except Exception:
        pass
    return ""

def ensure_previews(orders):
    """为所有附件的 path 生成预览链接，已缓存的跳过。返回 {path: preview_url}。"""
    paths = set()
    for d in orders.values():
        for a in d.get("_atts", []):
            if a.get("path"):
                paths.add(a["path"])
    cache = load_cache()
    todo = [p for p in paths if not cache.get(p)]
    if not todo:
        print(f"  [预览] {len(paths)} 个附件全部有缓存，跳过转换", flush=True)
        return cache
    print(f"  [预览] 需转换 {len(todo)} 个附件（已有缓存 {len(paths)-len(todo)} 个）...", flush=True)
    done = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(gen_preview, p): p for p in todo}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                url = fut.result()
            except Exception:
                url = ""
            if url:
                cache[p] = url
            done += 1
            if done % 20 == 0 or done == len(todo):
                print(f"         转换进度 {done}/{len(todo)}", flush=True)
    save_cache(cache)
    ok = sum(1 for p in paths if cache.get(p))
    print(f"  [预览] 完成：{ok}/{len(paths)} 个附件有预览链接", flush=True)
    return cache

def person(row, prefix):
    """把某类人员的完整信息打包成对象"""
    return {
        "name": row.get(prefix + "_NAME") or "",
        "shortDept": row.get(prefix + "_DEPT") or "",
        "account": row.get(prefix + "_ACCOUNT") or "",
        "duty": row.get(prefix + "_DUTY") or "",
        "org": row.get(prefix + "_ORG") or "",
        "position": row.get(prefix + "_POSITION") or "",
        "mobile": row.get(prefix + "_MOBILE") or "",
        "phone": row.get(prefix + "_PHONE") or "",
    }


def build_record(d, task, preview_cache, manual):
    """把一行主表数据 + 任务/预览信息，转成前端用的工单对象"""
    wid = d.get("ID") or ""
    mine = bool(task and task.get("assignee") == ME)

    def enrich_att(a):
        aid, apath = a.get("id", ""), a.get("path", "")
        online = manual.get(aid) or preview_cache.get(apath) or a.get("online", "") or ""
        return {**a, "dl": filedown_url(apath), "online": online}

    # 同一秒上传的多个附件按存储路径排，顺序和 OA 页面一致
    raw_atts = sorted(d.get("_atts", []),
                      key=lambda a: (a.get("time") or "", a.get("path") or "", a.get("name") or ""))
    ask_atts = [enrich_att(a) for a in raw_atts if a.get("role") != "answer"]
    ans_atts = [enrich_att(a) for a in raw_atts if a.get("role") == "answer"]

    # 操作记录：OA 里序号是整单流水（最新一条序号最大），列表也是倒序，这里保持一致
    ops = sorted(d.get("_ops") or [], key=lambda x: x.get("time") or "", reverse=True)
    total_ops = len(ops)
    for i, op in enumerate(ops):
        op["seq"] = total_ops - i

    return {
        "no": d.get("WORKORDER_NUMBER") or "",
        "id": wid,
        # 派给我的任务 → 办理页（可提交/转交）；其余 → 只读查看页
        "oaUrl": (oa_edit_url(wid, task) if (wid and mine)
                  else (OA_VIEW_URL + wid if wid else "")),
        "oaTask": (task or {}).get("name", ""),
        "oaMine": mine,
        # 快捷视图用：这条单是我提的 / 我是受理人（与流程任务在谁手里无关）
        "mineSubmit": d.get("CONSULT_USER") == ME or d.get("CREATE_BY") == ME,
        "mineAccept": d.get("ACCEPT_USER") == ME or d.get("REAL_ACCEPT_USER") == ME,
        "title": d.get("WORKORDER_TITLE") or "",
        "person": d.get("CONSULT_NAME") or d.get("INTRODUCE_NAME") or "",
        "dept": d.get("CONSULT_DEPT") or d.get("INTRODUCE_DEPT") or "",
        "introduce": d.get("INTRODUCE_NAME") or "",
        "introduceDept": d.get("INTRODUCE_DEPT") or "",
        "consult": d.get("CONSULT_NAME") or "",
        "consultDept": d.get("CONSULT_DEPT") or "",
        "accept": d.get("ACCEPT_NAME") or "",
        "acceptDept": d.get("ACCEPT_DEPT") or "",
        "people": {
            "consult": person(d, "CONSULT"),
            "introduce": person(d, "INTRODUCE"),
            "accept": person(d, "ACCEPT"),
        },
        "desc": d.get("WORKORDER_CONTENT") or "",
        "analysis": d.get("PROBLEM_ANALYSIS") or "",
        "solution": d.get("TOTAL_SOLUTION") or "",
        "state": STATE.get(d.get("WORKORDER_STATE"), d.get("WORKORDER_STATE") or ""),
        "stateCode": d.get("WORKORDER_STATE") or "",
        "source": SOURCE.get(d.get("QUESTION_SOURCE"), d.get("QUESTION_SOURCE") or ""),
        "qtype": QTYPE.get(d.get("QUESTION_TYPE"), d.get("QUESTION_TYPE") or ""),
        "serviceDir": d.get("SERVICE_DIR") or "",   # OA 的「服务目录」，如 永升物业应收中台
        "createDate": fmt(d.get("CREATE_DATE")),
        # OA 列表显示的创建时间 = 工单真正提交的时间（CONSULT_TIME），
        # CREATE_DATE 是建档行写入时间，草稿/预建单会早很多天
        "submitDate": fmt(d.get("CONSULT_TIME")) or fmt(d.get("CREATE_DATE")),
        "acceptDate": fmt(d.get("ACCEPT_TIME")),
        "finishDate": fmt(d.get("FINISH_TIME")),
        "satisfaction": SAT.get(d.get("OVERALL_SATISFACTION_LEVEL"), ""),
        "isSolve": "已解决" if d.get("IS_SOLVE") == "1" else ("未解决" if d.get("IS_SOLVE") == "2" else ""),
        "attachments": ask_atts,          # 提问人上传（问题描述里）
        "answerAttachments": ans_atts,    # 受理人处理时上传（解决方案里）
        "ops": ops,                       # 操作记录（流转历史，最新在上）
        "ai": d.get("_ai"),
    }


def fetch_rows(tmpl, keys, mark="<<NUMS>>", size=60, *, connection=None):
    """分批取数。MCP 的 run_query 单次最多返回 200 行，超过会静默截断，
    所以附件必须分批。一批返回满 200 行时再二分重查，避免「刚好压线」丢数据。"""
    if not keys:
        return []
    url, token = get_config() if connection is None else connection
    if mark == "<<IDS>>":
        def build(chunk):
            return tmpl.replace("<<IDS>>", ids_sql(chunk))
    else:
        def build(chunk):
            # nums_sql 同时处理 <<NUMS>>（AI 表）和 <<WHERE>>（流程任务表）
            return nums_sql(tmpl, chunk)

    def run(chunk):
        rows = to_records(call_tool(url, token, build(chunk)))
        if len(rows) >= MCP_ROW_LIMIT and len(chunk) > 1:
            mid = len(chunk) // 2
            return run(chunk[:mid]) + run(chunk[mid:])
        return rows

    out = []
    for i in range(0, len(keys), size):
        out.extend(run(keys[i:i + size]))
    return out


def fetch_main(url, token, where, order_by, top, offset, page_size, all_pages):
    def get_rows(start, size):
        return to_records(call_tool(url, token, main_sql(where, order_by, top, start, size)))

    if not all_pages:
        return get_rows(offset, page_size)

    rows, offset, page_ends = [], 0, set()
    while True:
        batch = get_rows(offset, SNAPSHOT_PAGE_SIZE)
        if not batch:
            return rows
        bounds = (batch[0].get("ID"), batch[-1].get("ID"))
        if bounds in page_ends:
            raise RuntimeError("主表分页未前进，已保留上次快照")
        page_ends.add(bounds)
        rows.extend(batch)
        if len(batch) < SNAPSHOT_PAGE_SIZE:
            return rows
        offset += len(batch)


def today_transfer_sql(today, after=""):
    """只查当天明确转给我的操作。同一张单多次转入只留最后一次时间。"""
    tomorrow = today + datetime.timedelta(days=1)
    target = sql_text(f"】已转交【{ME_NAME}】办理")
    cursor = f"AND r.WORKORDER_ID > {ids_sql([after])}" if after else ""
    return f"""
SELECT TOP {SNAPSHOT_PAGE_SIZE} r.WORKORDER_ID, CONVERT(varchar(23), MAX(r.OPERATE_TIME), 121) AS arrived
FROM dbo.T_WORKORDER_OPERATE_RECORD r
CROSS APPLY (VALUES (LTRIM(r.OPERATE_CONTENT))) AS logline(message)
CROSS APPLY (VALUES (CHARINDEX(N'】', logline.message))) AS actor(close_at)
WHERE r.OPERATE_TIME >= '{today:%Y%m%d}' AND r.OPERATE_TIME < '{tomorrow:%Y%m%d}'
 AND r.OPERATE_USER NOT IN ('0','') AND LEFT(logline.message, 1) = N'【' AND actor.close_at > 1
 AND CHARINDEX({target}, logline.message) = actor.close_at
 AND SUBSTRING(logline.message, actor.close_at + LEN({target}), 1) IN (N'', N'，', N',', N'。', N'！', N'!')
 AND r.WORKORDER_ID <> '' {cursor}
GROUP BY r.WORKORDER_ID
ORDER BY r.WORKORDER_ID"""


def fetch_today_transfers(connection, today):
    received, after = {}, ""
    while True:
        result = call_tool(*connection, today_transfer_sql(today, after))
        if result.get("truncated") or not {"WORKORDER_ID", "arrived"}.issubset(result.get("columns", [])):
            raise RuntimeError("今日转交记录读取不完整，已保留上次快照")
        rows = to_records(result)
        for row in rows:
            wid, arrived = row["WORKORDER_ID"], row["arrived"]
            if not isinstance(wid, str) or not wid or wid in received or not isinstance(arrived, str) or not arrived:
                raise RuntimeError("今日转交记录有无效或重复的标识，已保留上次快照")
            received[wid] = arrived
        if len(rows) < SNAPSHOT_PAGE_SIZE:
            return received
        after = rows[-1]["WORKORDER_ID"]


def snapshot_scope(received_ids):
    return f"({ME_WHERE}) OR w.ID IN ({ids_sql(received_ids)})" if received_ids else ME_WHERE


def fetch_sync_index(connection):
    """按不可变的主键翻页，避免新增或转派时 OFFSET 跳过已有行。"""
    # 当天转入单独查；不改变常规索引的查询计划，只有已转出去的少数工单才按 ID 补查。
    received = fetch_today_transfers(connection, datetime.date.today())
    index, numbers = {}, set()

    def read_scope(where):
        seed = SQL_SYNC_INDEX.replace("<<LIMIT>>", str(SNAPSHOT_PAGE_SIZE)).replace("<<ME>>", where)
        after = ""
        while True:
            result = call_tool(*connection, seed.replace("<<AFTER>>", after))
            if result.get("truncated") or not {"ID", *SYNC_INDEX_FIELDS}.issubset(result.get("columns", [])):
                raise RuntimeError("工单变更索引读取不完整，已保留上次快照")
            rows = to_records(result)
            for row in rows:
                wid, no = row["ID"], row["WORKORDER_NUMBER"]
                if not isinstance(wid, str) or not wid or not isinstance(no, str) or not no or wid in index or no in numbers:
                    raise RuntimeError("工单变更索引有无效或重复的标识，已保留上次快照")
                index[wid] = [row[field] for field in SYNC_INDEX_FIELDS] + [received.get(wid)]
                numbers.add(no)
            if len(rows) < SNAPSHOT_PAGE_SIZE:
                break
            after = f"AND w.ID > {ids_sql([rows[-1]['ID']])}"

    read_scope(ME_WHERE)
    missing = sorted(received.keys() - index.keys())
    for start in range(0, len(missing), SNAPSHOT_PAGE_SIZE):
        read_scope(f"w.ID IN ({ids_sql(missing[start:start + SNAPSHOT_PAGE_SIZE])})")
    return index


def timed_stage(timings, name, fn, *args, **kwargs):
    if timings is None:
        return fn(*args, **kwargs)
    start = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        # 并行阶段各写自己的键，所有任务退出后再汇总。
        timings[name] = timings.get(name, 0) + round((time.perf_counter() - start) * 1000)


def fetch_related(connection, nums, ids, *, snapshot, timings):
    """关联查询只返回原始行，工单组装在调用线程进行。"""
    # 同时查询提问侧（原 ID）和处理侧（ID + 'edit'）的附件。
    att_keys = [key for wid in ids for key in (wid, wid + "edit")]
    batch_sizes = SNAPSHOT_BATCH_SIZES if snapshot else HISTORY_BATCH_SIZES
    calls = {
        "attachments": (SQL_ATT_TMPL, att_keys, "<<IDS>>"),
        "operations": (SQL_OPREC_TMPL, ids, "<<IDS>>"),
        "workflow": (SQL_TASK_TMPL, nums),
        "ai": (SQL_AI_TMPL, nums),
    }
    optional = {
        "workflow": ("无法更新待办：读取流程任务失败，已保留上次快照",
                     "流程任务读取失败，OA 链接将退化为只读查看"),
        "operations": ("读取操作记录失败，已保留上次快照",
                       "操作记录读取失败，详情页将不显示流转历史"),
    }

    def read(name):
        try:
            return timed_stage(timings, name, fetch_rows, *calls[name],
                               size=batch_sizes[name], connection=connection)
        except Exception as e:
            if name not in optional:
                raise
            strict_message, fallback_message = optional[name]
            if snapshot:
                raise RuntimeError(strict_message) from e
            print(f"        [警告] {fallback_message}：{e}", flush=True)
            return []

    def read_group():
        if not snapshot:
            return {name: read(name) for name in ("attachments", "ai", "workflow", "operations")}
        with ThreadPoolExecutor(max_workers=SNAPSHOT_QUERY_WORKERS) as pool:
            pending = {pool.submit(read, name): name for name in calls}
            try:
                return {pending[f]: f.result() for f in as_completed(pending)}
            except Exception:
                for future in pending:
                    future.cancel()
                raise

    return timed_stage(timings, "related", read_group)


def collect(where, order_by=ORDER_NEWEST, top=None, with_preview=True, verbose=False,
            offset=None, page_size=50, all_pages=False, timings=None, *, connection=None):
    """按 WHERE 条件取工单，并补齐附件 / AI 答复 / 流程任务 / 预览链接。
    「我的工单」用 ME_WHERE；全库查询用关键词 WHERE + top 限制。"""
    url, token = get_config() if connection is None else connection

    if verbose:
        print("  [1/4] 工单主表...", flush=True)
    rows = timed_stage(timings, "main", fetch_main,
                       url, token, where, order_by, top, offset, page_size, all_pages)
    orders = {}
    for d in rows:
        num = d.get("WORKORDER_NUMBER")
        if num:
            orders[num] = d
    if verbose:
        print(f"        {len(orders)} 条工单", flush=True)
    if not orders:
        return []
    nums = list(orders)
    id2num = {d.get("ID"): num for num, d in orders.items() if d.get("ID")}
    if verbose:
        print("  [2/4] 读取附件、AI 答复、当前流程任务和操作记录...", flush=True)
    related = fetch_related((url, token), nums, list(id2num), snapshot=all_pages, timings=timings)

    for r in related["attachments"]:
        bid = r.get("BUSINESS_ID") or ""
        num = id2num.get(bid)
        if not num and bid.endswith("edit"):
            num = id2num.get(bid[:-4])
        if not num:
            continue
        try:
            size = int(r.get("SZ") or 0)
        except Exception:
            size = 0
        orders[num].setdefault("_atts", []).append({
            "id": r.get("ID") or "",
            "name": r.get("ATTACHMENT_NAME") or "",
            "path": r.get("ATTACHMENT_PATH") or "",
            "type": r.get("ATTACHMENT_TYPE") or "",
            "size": size,
            "online": r.get("ONLINE_PATH") or "",
            "role": "answer" if r.get("ROLE") == "answer" else "ask",
            "time": r.get("C_TIME") or "",
        })
    for r in related["ai"]:
        num = r.get("workorder_number")
        if num in orders:
            orders[num]["_ai"] = {
                "system": r.get("system_name") or "",
                "success": r.get("ai_success") or "",
                "count": r.get("ai_reply_count") or 0,
                "reply": r.get("ai_last_reply") or "",
            }
    tasks = {}
    for r in related["workflow"]:
        num = r.get("WORKORDER_NUMBER")
        if not num:
            continue
        t = {
            "id": r.get("TASK_ID") or "",
            "name": r.get("TASK_NAME") or "",
            "key": r.get("TASK_KEY") or "",
            "procIns": r.get("PROC_INS_ID") or "",
            "procDef": r.get("PROC_DEF_ID") or "",
            "assignee": r.get("ASSIGNEE") or "",
        }
        # 同一流程理论只有一个活动任务；若有多个，优先取派给我的
        if num not in tasks or t["assignee"] == ME:
            tasks[num] = t
    for r in related["operations"]:
        num = id2num.get(r.get("WORKORDER_ID") or "")
        if not num:
            continue
        uid = r.get("OPERATE_USER") or ""
        sys_row = uid in ("0", "", None)
        orders[num].setdefault("_ops", []).append({
            "id": r.get("ID") or "",
            "time": fmt(r.get("T") or ""),
            "user": "系统" if sys_row else (r.get("ONAME") or uid),
            "mine": uid == ME,
            "dept": "" if sys_row else (r.get("ODEPT") or ""),
            "deptPath": "" if sys_row else (r.get("ODEPT_PATH") or ""),
            "content": (r.get("CONTENT") or "").strip(),
            "sys": sys_row,
        })
    if verbose:
        print("  [3/4] 生成附件在线预览链接...", flush=True)
    preview_cache = timed_stage(timings, "preview", ensure_previews, orders) if with_preview else load_cache()

    # 合并手动补充的附件预览链接（按附件ID）
    manual = {}
    try:
        with open(LINKS_JSON, "r", encoding="utf-8") as f:
            manual = json.load(f).get("byAttachId", {}) or {}
    except Exception:
        pass

    return [build_record(d, tasks.get(num), preview_cache, manual) for num, d in orders.items()]


def sql_text(value):
    return "N'" + value.replace("'", "''") + "'"


def sql_like(column, value, *, prefix=False):
    escaped = re.sub(r"[!%_\[]", lambda m: "!" + m[0], value)
    pattern = ("" if prefix else "%") + escaped + "%"
    return f"{column} LIKE {sql_text(pattern)} ESCAPE N'!'"


def phone_digits(kw):
    if not re.fullmatch(r"\+?[0-9()\s-]+", kw):
        return ""
    digits = re.sub(r"[^0-9]", "", kw)
    if len(digits) == 13 and digits.startswith("861"):
        return digits[2:]
    return digits


def _people_filter(kw, *, phone=False, exact=False):
    """优先预查少量人员；同名过多时交给数据库处理全量，不截断人员。"""
    if phone:
        if exact:
            # 手机常按原值存储，座机也允许带区号分隔符和常见国家码。
            tel = "REPLACE(REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '(', ''), ')', '')"
            mobile = "REPLACE(REPLACE(mobile, ' ', ''), '-', '')"
            values = sql_nums([kw, "+86" + kw, "86" + kw]) if len(kw) == 11 else sql_nums([kw])
            cond = f"(mobile IN ({values}) OR {mobile} IN ({values}) OR {tel} IN ({values}))"
        else:
            cond = "(" + " OR ".join(sql_like(f, kw) for f in ("mobile", "phone")) + ")"
    else:
        cond = sql_like("name", kw)

    subquery = f"SELECT id FROM dbo.sys_user WHERE {cond}"
    limit = 64
    rows = to_records(call_tool(*get_config(),
        f"SELECT TOP {limit + 1} id AS user_id FROM dbo.sys_user WHERE {cond} ORDER BY id"))
    ids = [str(r["user_id"]) for r in rows if r.get("user_id")]
    if len(rows) > limit:
        criteria = subquery
    elif ids:
        criteria = sql_nums(ids)
    else:
        return ""
    return "(" + " OR ".join(f"w.{role} IN ({criteria})" for role in PERSON_ROLES) + ")"


def _common_filters(state="", date_from="", date_to=""):
    """全库查询的公共筛选：状态、提交日期区间（左闭右开）。
    值都做白名单/格式校验后再拼 SQL，避免注入。"""
    fs = []
    if state and re.fullmatch(r"[0-3]", str(state)):
        fs.append(f"w.WORKORDER_STATE = '{state}'")
    for value, op in ((date_from, ">="), (date_to, "<")):
        if value and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            day = datetime.date.fromisoformat(value).isoformat()
            fs.append(f"COALESCE(w.CONSULT_TIME, w.CREATE_DATE) {op} '{day}'")
    return fs


def search_orders(kw, limit=50, offset=0, state="", date_from="", date_to=""):
    """全库查询（不限「与我相关」），按输入自动选路：
    1) 完整电话：走人员电话字段，不误当成工单号
    2) 工单号样式：先精确匹配，再查前缀
    3) 其余：查工单字段以及关联人员姓名或电话

    筛选与分页都在数据库里做：状态、提交日期区间、offset/limit。
    返回 (orders, has_more)。
    """
    kw = (kw or "").strip()
    if not kw:
        return [], False
    limit = max(1, min(100, int(limit)))
    offset = max(0, int(offset))
    fs = _common_filters(state, date_from, date_to)
    tail = (" AND " + " AND ".join(fs)) if fs else ""

    phone = phone_digits(kw)
    full_phone = bool(phone and (len(phone) == 11 or (phone.startswith("0") and 10 <= len(phone) <= 12)))
    if full_phone:
        cond = _people_filter(phone, phone=True, exact=True)
        if not cond:
            return [], False
    elif re.fullmatch(r"[0-9]{8,}", kw):
        hit = collect(f"w.WORKORDER_NUMBER = '{kw}'" + tail, top=2, with_preview=False)
        if hit:
            return (hit if offset == 0 else []), False
        parts = [sql_like("w.WORKORDER_NUMBER", kw, prefix=True)]
        if len(kw) <= 10:
            parts.append(_people_filter(kw, phone=True))
        cond = "(" + " OR ".join(filter(None, parts)) + ")"
    else:
        parts = [sql_like(field, kw) for field in
                 ("w.WORKORDER_NUMBER", "w.WORKORDER_TITLE", "w.WORKORDER_CONTENT")]
        parts.append(_people_filter(phone or kw, phone=bool(phone)))
        cond = "(" + " OR ".join(filter(None, parts)) + ")"

    rows = collect(cond + tail, with_preview=False, offset=offset, page_size=limit + 1)
    return rows[:limit], len(rows) > limit


def load_snapshot():
    try:
        with open(OUT_JS, encoding="utf-8") as f:
            text = f.read()
        if text.startswith(SNAPSHOT_PREFIX):
            data = json.loads(text[len(SNAPSHOT_PREFIX):].rstrip().removesuffix(";"))
            if isinstance(data, dict) and isinstance(data.get("orders"), list) and data.get("syncTime"):
                return data
    except (OSError, ValueError):
        pass
    return {}


def records_by_id(orders):
    by_id, numbers = {}, set()
    for order in orders:
        wid, no = order.get("id"), order.get("no")
        if not isinstance(wid, str) or not wid or not isinstance(no, str) or not no or wid in by_id or no in numbers:
            raise ValueError("工单快照有无效或重复的标识")
        by_id[wid] = order
        numbers.add(no)
    return by_id


def sync_snapshot(timings, *, maintenance=False):
    previous = load_snapshot()
    try:
        old = records_by_id(previous.get("orders", []))
    except (AttributeError, ValueError):
        previous, old = {}, {}
    state = previous.get("_sync")
    if not isinstance(state, dict):
        state = {}
    old_index, full_at = state.get("index"), state.get("fullAt")
    has_index = (state.get("version") == SYNC_INDEX_VERSION
                 and isinstance(old_index, dict) and type(full_at) is int
                 and previous.get("count") == len(old))
    now = int(time.time())
    full = not has_index or (maintenance and not 0 <= now - full_at < FULL_SYNC_INTERVAL)
    connection = get_config()
    index = timed_stage(timings, "changeProbe", fetch_sync_index, connection)
    received_ids = [wid for wid, mark in index.items() if mark[RECEIPT_MARK_FIELD]]
    # 当天转入后又转出去的单仍属于当天到手。在探测时已确认范围，取详情只用这些 ID，
    # 不为每批详情重复查操作记录表的当天转入。
    scope = snapshot_scope(received_ids)

    def read_details(where):
        return records_by_id(collect(where, all_pages=True, verbose=True, timings=timings,
                                     connection=connection))

    if full:
        print("  建立或核对全量快照...", flush=True)
        current = read_details(scope)
        full_at = now
    else:
        dirty = [wid for wid, mark in index.items()
                 if wid not in old or old[wid]["no"] != mark[0] or old_index.get(wid) != mark]
        current = {wid: old[wid] for wid in index if wid in old}
        print(f"  [增量] 需读取 {len(dirty)} 条工单详情", flush=True)
        for start in range(0, len(dirty), SNAPSHOT_PAGE_SIZE):
            batch = dirty[start:start + SNAPSHOT_PAGE_SIZE]
            refreshed = read_details(f"w.ID IN ({ids_sql(batch)}) AND ({scope})")
            if refreshed.keys() != set(batch) or any(row["no"] != index[wid][0] for wid, row in refreshed.items()):
                raise RuntimeError("读取时工单范围发生变动，请重试；已保留上次快照")
            current.update(refreshed)

    # 先观察签名，再读详情。读取过程中出现的新工单不预先承认签名，下轮会重查。
    next_state = {
        "version": SYNC_INDEX_VERSION,
        "fullAt": full_at,
        "index": {wid: mark for wid, mark in index.items()
                  if wid in current and current[wid]["no"] == mark[0]},
    }
    stats = {
        "mode": "full" if full else "incremental",
        "added": len(current.keys() - old.keys()),
        "updated": sum(current[wid] != old[wid] for wid in current.keys() & old.keys()),
        "removed": len(old.keys() - current.keys()),
    }
    if full or next_state != state or current != old:
        orders = sorted(current.values(), key=lambda row: (row["submitDate"], row["id"]), reverse=True)
        payload = {
            "syncTime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "owner": ME_NAME,
            "count": len(orders),
            "orders": orders,
            "_sync": next_state,
        }
        js = SNAPSHOT_PREFIX + json.dumps(payload, ensure_ascii=False) + ";\n"
        timed_stage(timings, "write", write_atomic, OUT_JS, js)
    print(f"\n同步完成：新增 {stats['added']}，更新 {stats['updated']}，移出 {stats['removed']}，"
          f"本地共 {len(current)} 条", flush=True)
    return stats


def main(*, maintenance=False):
    print("连接工单库...", flush=True)
    timings = {}
    try:
        stats = sync_snapshot(timings, maintenance=maintenance)
        print("SYNC_RESULT " + json.dumps(stats, sort_keys=True), flush=True)
    finally:
        print("SYNC_STAGE_MS " + json.dumps(timings, sort_keys=True), flush=True)


if __name__ == "__main__":
    try:
        main(maintenance="--maintenance" in sys.argv[1:])
    except Exception as e:
        print(f"\n同步失败：{type(e).__name__}: {e}", file=sys.stderr)
        print("请确认：1) 在公司内网  2) ~/.workbuddy/mcp.json 中 it-ticket-db 配置正确", file=sys.stderr)
        sys.exit(1)
