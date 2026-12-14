import json, base64, os

BASE = "/Users/nadong/.workbuddy/projects/Users-nadong-WorkBuddy-2026-11-23-13-55-39/baf7680a-956a-4c95-bcf0-0b7c4ea0c24c/tool-results"
MAIN = f"{BASE}/mcp-it-ticket-db-run_query-1795417561707-48fed7.txt"
ATT = f"{BASE}/mcp-it-ticket-db-run_query-1795417644944-c801f4.txt"
AI = f"{BASE}/mcp-it-ticket-db-run_query-1795417664304-19cdb7.txt"

def load(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

# 主表
md = load(MAIN)
cols = md["columns"]
orders = {}
for r in md["rows"]:
    d = dict(zip(cols, r))
    num = d["WORKORDER_NUMBER"]
    orders[num] = d

# 附件（聚合串）
ad = load(ATT)
acols = ad["columns"]
ai_att = acols.index("ATTS")
for r in ad["rows"]:
    num = r[0]
    atts_str = r[ai_att] or ""
    atts = []
    if atts_str:
        for block in atts_str.split("|@|"):
            if not block:
                continue
            parts = block.split("|#|")
            name = parts[0] if len(parts) > 0 else ""
            path = parts[1] if len(parts) > 1 else ""
            typ = parts[2] if len(parts) > 2 else ""
            size = parts[3] if len(parts) > 3 else "0"
            try:
                size = int(size)
            except:
                size = 0
            atts.append({"name": name, "path": path, "type": typ, "size": size})
    if num in orders:
        orders[num]["attachments"] = atts

# AI 答复
aidata = load(AI)
aicols = aidata["columns"]
reply_idx = aicols.index("ai_last_reply")
sys_idx = aicols.index("system_name")
succ_idx = aicols.index("ai_success")
cnt_idx = aicols.index("ai_reply_count")
for r in aidata["rows"]:
    num = r[0]
    if num in orders:
        orders[num]["ai_reply"] = {
            "system": r[sys_idx] or "",
            "success": r[succ_idx] or "",
            "count": r[cnt_idx] or 0,
            "reply": r[reply_idx] or "",
        }

# 状态映射
STATE = {"0": "草稿/新建", "1": "受理中", "2": "待反馈", "3": "已评价"}
SOURCE = {"3": "工单系统", "4": "钉钉", "5": "门户", "6": "客服系统"}
QTYPE = {"1": "业务咨询", "2": "操作咨询", "3": "系统问题", "4": "权限", "5": "新需求", "6": "数据问题", "8": "基础配置", "9": "接口问题", "10": "硬件问题", "11": "网络问题"}
SAT = {"1": "非常不满意", "2": "不满意", "3": "一般", "4": "满意", "5": "非常满意"}

def fmt_date(s):
    if not s:
        return ""
    return s.replace("T", " ")[:19]

final = []
for num, d in orders.items():
    # 主要联系人：优先咨询人，否则提出人
    person = d.get("CONSULT_NAME") or d.get("INTRODUCE_NAME") or ""
    dept = d.get("CONSULT_DEPT") or d.get("INTRODUCE_DEPT") or ""
    final.append({
        "no": num,
        "title": d.get("WORKORDER_TITLE") or "",
        "person": person,
        "dept": dept,
        "introduce": d.get("INTRODUCE_NAME") or "",
        "introduceDept": d.get("INTRODUCE_DEPT") or "",
        "consult": d.get("CONSULT_NAME") or "",
        "consultDept": d.get("CONSULT_DEPT") or "",
        "accept": d.get("ACCEPT_NAME") or "",
        "acceptDept": d.get("ACCEPT_DEPT") or "",
        "desc": d.get("WORKORDER_CONTENT") or "",
        "analysis": d.get("PROBLEM_ANALYSIS") or "",
        "solution": d.get("TOTAL_SOLUTION") or "",
        "state": STATE.get(d.get("WORKORDER_STATE"), d.get("WORKORDER_STATE") or ""),
        "stateCode": d.get("WORKORDER_STATE") or "",
        "source": SOURCE.get(d.get("QUESTION_SOURCE"), d.get("QUESTION_SOURCE") or ""),
        "qtype": QTYPE.get(d.get("QUESTION_TYPE"), d.get("QUESTION_TYPE") or ""),
        "createDate": fmt_date(d.get("CREATE_DATE")),
        "acceptDate": fmt_date(d.get("ACCEPT_TIME")),
        "finishDate": fmt_date(d.get("FINISH_TIME")),
        "satisfaction": SAT.get(d.get("OVERALL_SATISFACTION_LEVEL"), ""),
        "isSolve": "已解决" if d.get("IS_SOLVE") == "1" else ("未解决" if d.get("IS_SOLVE") == "2" else ""),
        "attachments": d.get("attachments", []),
        "ai": d.get("ai", d.get("ai_reply")),
    })

final.sort(key=lambda x: x["createDate"], reverse=True)

out = "/Users/nadong/WorkBuddy/2026-11-23-13-55-39/工单快查/data.json"
with open(out, "w", encoding="utf-8") as f:
    json.dump(final, f, ensure_ascii=False)

print("orders:", len(final))
print("with ai:", sum(1 for x in final if x.get("ai")))
print("with attachments:", sum(1 for x in final if x.get("attachments")))
print("size:", os.path.getsize(out), "bytes")
