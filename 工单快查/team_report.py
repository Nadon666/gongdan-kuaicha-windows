"""按 OA 实际提交处理的操作记录，按需查询本组报表。"""
import datetime as dt
import html
import re

import sync


TEAM = "运维组"
PERIODS = ("day", "week")
PAGE_SIZE = 12
MAX_PEOPLE_ROWS = sync.MCP_ROW_LIMIT - 1
OA_TZ = dt.timezone(dt.timedelta(hours=8))
MEMBER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
AUTO_TITLE = re.compile(r".+? \d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})? 咨询")


def window(period, today=None):
    if period not in PERIODS:
        raise ValueError("无效报表周期")
    if today is None:
        today = dt.datetime.now(OA_TZ).date()
    start = today if period == "day" else today - dt.timedelta(days=today.weekday())
    return start, today + dt.timedelta(days=1)


def handled_source(start, end, member=""):
    # 和个人的「已提交处理」同口径：正文必须开头是 OA 的操作前缀，
    # 转交意见里提到「已处理完毕」不能算。归属用操作人 ID，不用主表受理人。
    person = f"AND r.OPERATE_USER = {sync.sql_text(member)}" if member else ""
    return f"""
FROM dbo.T_WORKORDER_OPERATE_RECORD r
JOIN dbo.sys_user u ON u.id = r.OPERATE_USER
JOIN dbo.T_WORKORDER w ON w.ID = r.WORKORDER_ID
CROSS APPLY (VALUES (LTRIM(r.OPERATE_CONTENT))) AS logline(message)
CROSS APPLY (VALUES (CHARINDEX(N'】', logline.message))) AS actor(close_at)
WHERE r.OPERATE_TIME >= '{start:%Y%m%d}' AND r.OPERATE_TIME < '{end:%Y%m%d}'
 AND u.BELONGDEPARTMENT = {sync.sql_text(TEAM)}
 AND r.OPERATE_USER NOT IN ('0','') AND w.WORKORDER_NUMBER <> '' {person}
 AND LEFT(logline.message, 1) = N'【' AND actor.close_at > 1
 AND SUBSTRING(logline.message, actor.close_at + 1, LEN(N'已处理完毕')) = N'已处理完毕'
 AND SUBSTRING(logline.message, actor.close_at + 1 + LEN(N'已处理完毕'), 1)
     IN (N'', N'，', N',', N'。', N'！', N'!', N'：', N':')"""


def overview_sql(start, end):
    # 团队也按工单去重，不能把多人办理过的同一张单加总成多张。
    return f"""
SELECT TOP {MAX_PEOPLE_ROWS} GROUPING(u.id) AS is_total, u.id AS member_id, u.name AS member_name,
 COUNT(DISTINCT r.WORKORDER_ID) AS handled
{handled_source(start, end)}
GROUP BY GROUPING SETS ((), (u.id, u.name))
ORDER BY is_total DESC, handled DESC, u.id"""


def tickets_sql(start, end, member, offset):
    if not MEMBER_ID.fullmatch(member) or type(offset) is not int or not 0 <= offset <= 10000:
        raise ValueError("无效办理人或分页")
    return f"""
SELECT w.ID AS wid, w.WORKORDER_NUMBER AS no, w.WORKORDER_TITLE AS title,
 LEFT(CONVERT(nvarchar(max), w.WORKORDER_CONTENT), 240) AS sample,
 wc.NAME AS service, CONVERT(varchar(19), handled.handled_at, 120) AS handled_at,
 COUNT(*) OVER () AS total
FROM (
 SELECT r.WORKORDER_ID AS wid, MAX(r.OPERATE_TIME) AS handled_at
 {handled_source(start, end, member)}
 GROUP BY r.WORKORDER_ID
) AS handled
JOIN dbo.T_WORKORDER w ON w.ID = handled.wid
LEFT JOIN dbo.[T_WORKORDER_CATEGORY ] wc ON wc.ID = w.BELONG_SYSTEM
ORDER BY handled.handled_at DESC, w.ID DESC
OFFSET {offset} ROWS FETCH NEXT {PAGE_SIZE} ROWS ONLY"""


def query_rows(connection, sql, columns):
    result = sync.call_tool(*connection, sql)
    if result.get("truncated") or not set(columns).issubset(result.get("columns", [])):
        raise RuntimeError("团队报表查询不完整")
    return sync.to_records(result)


def fetch_overview(connection, start, end):
    rows = query_rows(connection, overview_sql(start, end), ("is_total", "member_id", "member_name", "handled"))
    if not rows or len(rows) >= MAX_PEOPLE_ROWS or int(rows[0]["is_total"]) != 1:
        raise RuntimeError("团队统计结果不完整")
    total = int(rows[0]["handled"])
    people, seen = [], set()
    for row in rows[1:]:
        member = str(row["member_id"] or "")
        count = int(row["handled"])
        if not MEMBER_ID.fullmatch(member) or member in seen or int(row["is_total"]) != 0 or not 0 < count <= total:
            raise RuntimeError("办理人员统计无效")
        seen.add(member)
        people.append({"id": member, "name": str(row["member_name"] or "").strip() or "未署名",
                       "count": count, "mine": member == sync.ME})
    return {"people": people, "total": total}


def summary(title, sample):
    title = " ".join(html.unescape(str(title or "")).split())
    first_line = next((line for line in html.unescape(str(sample or "")).splitlines() if line.strip()), "")
    summary = " ".join(first_line.split()) if not title or AUTO_TITLE.fullmatch(title) else title
    return (summary or title or "未填写问题描述")[:120]


def fetch_tickets(connection, start, end, member, offset):
    rows = query_rows(connection, tickets_sql(start, end, member, offset),
                      ("wid", "no", "title", "sample", "service", "handled_at", "total"))
    total = int(rows[0]["total"]) if rows else 0
    orders, seen = [], set()
    if len(rows) > PAGE_SIZE or (rows and total < offset + len(rows)):
        raise RuntimeError("办理明细分页无效")
    for row in rows:
        wid, no, handled_at = (str(row[key] or "") for key in ("wid", "no", "handled_at"))
        if not wid or not no or not handled_at or wid in seen or int(row["total"]) != total:
            raise RuntimeError("办理明细不完整")
        seen.add(wid)
        orders.append({"id": wid, "no": no, "summary": summary(row["title"], row["sample"]),
                       "serviceDir": str(row["service"] or ""), "handledAt": handled_at})
    next_offset = offset + len(orders)
    return {"member": member, "offset": offset, "total": total, "orders": orders,
            "previousOffset": max(0, offset - PAGE_SIZE) if offset else None,
            "nextOffset": next_offset if orders and next_offset < total and next_offset <= 10000 else None}
