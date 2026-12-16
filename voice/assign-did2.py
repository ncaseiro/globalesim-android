#!/usr/bin/env python3
"""Give someone a second number of their own from the pool:  assign-did2.py <company id> <ext> <number>
For the owner (whose line holds the company's main number) the second number rings them directly instead of the menu.
Run as the phone system's user:  sudo -u asterisk timeout 60 python3 assign-did2.py 2 706 8307798288"""
import sys
sys.path.insert(0, "/opt/gsvoice")
import gsvoice as g

cid, ext, num = int(sys.argv[1]), sys.argv[2], g.digits(sys.argv[3])
num = ("1" + num) if len(num) == 10 else num
con = g.db()
try:
    c = con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (cid, ext)).fetchone()
    if not c: sys.exit(f"STOP: no active extension {ext} in company {cid}")
    if c["did2"]: sys.exit(f"STOP: extension {ext} already has a second number ({c['did2']})")
    st = con.execute("SELECT * FROM stock WHERE number=?", (num,)).fetchone()
    if not st: sys.exit(f"STOP: {num} is not in the pool")
    used = con.execute("SELECT 1 FROM customers WHERE did=? OR did2=? UNION SELECT 1 FROM departments WHERE did=?", (num, num, num)).fetchone()
    if used: sys.exit(f"STOP: {num} is already in use")
    con.execute("DELETE FROM stock WHERE number=?", (num,))
    con.execute("UPDATE customers SET did2=?, phone_id2=?, did2_cc=NULL, did2_pending=NULL WHERE sip_user=?", (num, st["phone_id"], c["sip_user"]))
    g.event(con, c["sip_user"], "did2", f"{num} own number (from the pool)")
    con.commit()
    print(f"DONE: {num} now rings {c['display_name']} (ext {ext}) directly")
finally:
    con.close()
try: g.sms_attach(st["phone_id"])        # texts to the new number arrive too
except Exception: pass
