#!/usr/bin/env python3
"""Set the caller-ID name (CNAM) on all of a company's Telnyx numbers.  usage: cnam.py <company id> "ACE DORAN"  [--check]"""
import json, re, sqlite3, sys, urllib.request, urllib.parse
cid, name = int(sys.argv[1]), re.sub(r"[^A-Za-z0-9 ]", "", sys.argv[2]).upper()[:15]
check = "--check" in sys.argv
C = json.load(open("/etc/gsvoice/gsvoice.json")); key = C["telnyx_api_key"]; base = C.get("telnyx_api_base", "https://api.telnyx.com/v2").rstrip("/")
con = sqlite3.connect("file:/var/lib/gsvoice/gsvoice.db?mode=ro", uri=True, timeout=5)
nums = set()
for a, b in con.execute("SELECT did, did2 FROM customers WHERE company_id=? AND status<>'canceled'", (cid,)): nums |= {a, b}
for (d,) in con.execute("SELECT did FROM departments WHERE company_id=?", (cid,)): nums.add(d)
con.close()
nums = sorted("+" + re.sub(r"\D", "", n) for n in nums if n and len(re.sub(r"\D", "", n)) >= 11)
def T(method, path, body=None):
    r = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try: return json.loads(urllib.request.urlopen(r, timeout=30).read() or b"{}")
    except urllib.error.HTTPError as e: return {"error": e.read().decode(errors="replace")[:200]}
print(f"Caller name to set: {name}")
for n in nums:
    j = T("GET", "/phone_numbers?filter[phone_number]=" + urllib.parse.quote(n))
    d = (j.get("data") or [None])[0]
    if not d: print(f"{n}: not in this Telnyx account — skipped"); continue
    if check:
        v = T("GET", f"/phone_numbers/{d['id']}/voice").get("data") or {}
        print(f"{n}: now = {((v.get('cnam_listing') or {}).get('cnam_listing_details') or '(none)')}"); continue
    r = T("PATCH", f"/phone_numbers/{d['id']}/voice", {"cnam_listing": {"cnam_listing_enabled": True, "cnam_listing_details": name}})
    print(f"{n}: " + ("set to " + name if "data" in r else "FAILED " + r.get("error", "")))
