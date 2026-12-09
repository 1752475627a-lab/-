
import json, sys
orders = {"SO-1001": {"amount": "198.00", "discount": "10.00", "custom": false}, "SO-3202": {"amount": "320.00", "discount": "25.00", "custom": false}, "SO-9001": {"amount": "199.00", "discount": "0.00", "custom": true}}
status = sys.argv[1]
oid = sys.argv[2]
order = orders[oid]
def out(d):
    print(json.dumps(d, ensure_ascii=False))
if "refund" in status:
    if order["custom"]:
        out({"ok": False, "reason": "定制款不予退款"}); sys.exit(1)
    amount = order["amount"]
    out({"ok": True, "order_id": oid, "amount": amount})
elif "verify" in status:
    out({"ok": True, "order_id": oid, "verified": True})
else:
    out({"order_id": oid, "refund_amount": order["amount"]}); sys.exit(0)
