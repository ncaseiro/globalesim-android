#!/usr/bin/env python3
"""Read-only health check for the phone server.  usage (as asterisk): check.py [days]   — opens the DB read-only, changes nothing."""
import datetime as dt, glob, os, sqlite3, subprocess, sys
days = int(sys.argv[1]) if len(sys.argv) > 1 else 3
def sh(c):
    try: return subprocess.run(c, shell=True, capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception as e: return f"? ({e})"
print("== Server ==")
print("Up:", sh("uptime -p"), "| disk free:", sh("df -h / | awk 'NR==2{print $4}'"))
for s in ("asterisk", "gsvoice-api"): print(f"{s}: {sh('systemctl is-active ' + s)}")
print("Telnyx:", sh("asterisk -rx 'pjsip show registrations' | grep -c Registered"), "registered")
con = sqlite3.connect("file:/var/lib/gsvoice/gsvoice.db?mode=ro", uri=True, timeout=5); con.row_factory = sqlite3.Row
co = con.execute("SELECT * FROM companies WHERE id=2").fetchone()
us = con.execute("SELECT * FROM customers WHERE company_id=2 AND status='active' ORDER BY ext").fetchall()
cols = us[0].keys() if us else []
print("\n== Ace Doran team ==")
cont = sh("asterisk -rx 'pjsip show contacts'")
for u in us:
    online = [l.split()[1].split("/")[0] for l in cont.splitlines() if l.strip().startswith("Contact:") and u["sip_user"] in l and "Avail" in l]
    kinds = sorted({("desk" if "-desk" in o else "computer" if "-web" in o else "app") for o in online})
    dnd = " DND ON" if "dnd" in cols and u["dnd"] else ""
    print(f"  {u['ext'] if 'ext' in cols else ''} {u['display_name'] if 'display_name' in cols else u['sip_user']}: {', '.join(kinds) or 'OFFLINE'}{dnd}")
since = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
ids = [u["sip_user"] for u in us]; q = ",".join("?" * len(ids))
calls = con.execute(f"SELECT * FROM calls WHERE started_at>=? AND sip_user IN ({q})", (since, *ids)).fetchall() if ids else []
inc = [c for c in calls if c["direction"] == "in"]; out = [c for c in calls if c["direction"] == "out"]
ans = [c for c in inc if ("answered_by" in c.keys() and c["answered_by"]) or c["result"] == "answered"]
print(f"\n== Calls, last {days} days ==")
print(f"  In: {len(inc)}  answered: {len(ans)}  missed: {len(inc) - len(ans)}  |  Out: {len(out)}")
by = {}
for c in inc: by[c["started_at"][:10]] = by.get(c["started_at"][:10], 0) + 1
for d in sorted(by): print(f"   {d}: {by[d]} in")
print("\n== Call insights ==")
try:
    n = con.execute("SELECT COUNT(*), SUM(follow_up), SUM(mood='upset') FROM call_insights WHERE company_id=2 AND started_at>=?", (since,)).fetchone()
    print(f"  Summaries: {n[0]}  follow-ups: {n[1] or 0}  upset: {n[2] or 0}")
except Exception as e: print("  table not ready:", e)
w = glob.glob("/var/lib/gsvoice/rec/c*.wav")
print(f"  Recordings waiting: {len(w)}" + (f" (oldest {int((dt.datetime.now().timestamp() - min(os.path.getmtime(f) for f in w)) / 60)} min)" if w else ""))
print("  Recording on:", "yes" if co and '"rec": true' in (co["holdq_json"] or "") else "NO")
