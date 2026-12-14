import json

src = "/Users/nadong/.workbuddy/projects/Users-nadong-WorkBuddy-2026-11-23-13-55-39/baf7680a-956a-4c95-bcf0-0b7c4ea0c24c/tool-results/mcp-it-ticket-db-run_query-1795417561707-48fed7.txt"
with open(src, "r", encoding="utf-8") as f:
    data = json.load(f)

cols = data["columns"]
rows = data["rows"]
records = [dict(zip(cols, r)) for r in rows]

out = "/Users/nadong/WorkBuddy/2026-11-23-13-55-39/工单快查/main_orders.json"
with open(out, "w", encoding="utf-8") as f:
    json.dump(records, f, ensure_ascii=False, indent=1)

print("records:", len(records))
print("sample:", json.dumps(records[0], ensure_ascii=False)[:600])
