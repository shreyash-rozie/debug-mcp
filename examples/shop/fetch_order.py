"""Example source script. A real one would log in here and call an API; the MCP never sees the login."""

import json
import sys

ORDERS = {
    "A-1": ("10%", 90.0),
    "A-2": ("10 %", 100.0),
    "NONE": None,
}

order_id = sys.argv[1]
if order_id not in ORDERS:
    sys.exit(f"order {order_id} not found")  # non-zero exit: a failure, not "no records"

records = []
if ORDERS[order_id]:
    discount, total = ORDERS[order_id]
    records = [
        {"type": "ORDER_PLACED", "at": "2026-01-05T10:00:00Z", "phone": "+14165550123", "subtotal": 100.0},
        {"type": "DISCOUNT_APPLIED", "at": "2026-01-05T10:00:01Z", "input": json.dumps({"code": discount})},
        {"type": "TOTAL_CHARGED", "at": "2026-01-05T10:00:02Z", "result": json.dumps({"total": total})},
    ]
print(json.dumps({"summary": f"order {order_id}: {len(records)} events", "records": records}))
