#!/usr/bin/env python3
"""AI call insights: "This call may be recorded…" on incoming company calls, the answered call is recorded, and a cron job
turns each recording into a transcript + summary (then deletes the audio)."""
import os, shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
ch = False
A_OLD = " same => n,Set(__TRANSFER_CONTEXT=gs-transfer)\n"
A_NEW = A_OLD + ' same => n,ExecIf($["${GS_RECMSG}" != ""]?Playback(${GS_RECMSG}))\n'
if "GS_RECMSG" not in s and A_OLD in s: s = s.replace(A_OLD, A_NEW, 1); ch = True
B_OLD = "[gs-ans]\nexten => s,1,AGI(gs-agi.py,ans,${ARG1},${CHANNEL(endpoint)},${ARG2})\n"
B_NEW = B_OLD + ' same => n,ExecIf($["${GS_REC}" = "1"]?MixMonitor(/var/lib/gsvoice/rec/c${ARG1}-${EPOCH}.wav))\n'
if "MixMonitor(/var/lib/gsvoice/rec" not in s and B_OLD in s: s = s.replace(B_OLD, B_NEW, 1); ch = True
C_OLD = "[gs-outans]\nexten => s,1,Set(GS_ANS=${EPOCH})\n"
C_NEW = C_OLD + ' same => n,ExecIf($["${GS_RECOUT}" = "1"]?MixMonitor(/var/lib/gsvoice/rec/c${ARG1}-${EPOCH}.wav))\n'
OLD_PB = ' same => n,ExecIf($["${GS_RECOUT}" != ""]?Playback(${GS_RECOUT}))\n'          # earlier version: notice to the person called — removed
if OLD_PB in s: s = s.replace(OLD_PB, "").replace('$["${GS_RECOUT}" != ""]?MixMonitor', '$["${GS_RECOUT}" = "1"]?MixMonitor'); ch = True; print("outgoing calls: notice removed")
if "GS_RECOUT" not in s and C_OLD in s: s = s.replace(C_OLD, C_NEW, 1); ch = True; print("outgoing calls: recording added (no notice)")
D_OLD = " same => n(ext),Gosub(gs-pushwait,s,1(GS_DIALS))\n same => n,Dial(${GS_DIALS},25)\n same => n,Goto(gs-vm,s,1)\n"
D_NEW = " same => n(ext),Gosub(gs-pushwait,s,1(GS_DIALS))\n same => n,Dial(${GS_DIALS},25,U(gs-ans^${GS_CALLID}^${GS_DEPT}))\n same => n,Goto(gs-vm,s,1)\n"
if D_OLD in s: s = s.replace(D_OLD, D_NEW, 1); ch = True; print("forwarded calls: recording added")
if ch:
    shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S")); open(P, "w").write(s); print("call recording for insights added")
else: print("call recording already installed" if "GS_RECMSG" in s else "NOTE: menu layout not recognised, nothing changed")
os.makedirs("/var/lib/gsvoice/rec", exist_ok=True)
open("/etc/cron.d/gsvoice-insights", "w").write("*/5 * * * * asterisk /usr/bin/python3 /opt/gsvoice/gsvoice.py insights --quiet >/dev/null 2>&1\n")
if len(sys.argv) > 1 and sys.argv[1].isdigit():          # insights-patch.py <company id>: switch recording + insights on for that company
    import json, sqlite3
    con = sqlite3.connect("/var/lib/gsvoice/gsvoice.db", timeout=10)
    r = con.execute("SELECT name, holdq_json FROM companies WHERE id=?", (int(sys.argv[1]),)).fetchone()
    if r:
        h = json.loads(r[1] or "{}"); h["rec"] = True
        con.execute("UPDATE companies SET holdq_json=? WHERE id=?", (json.dumps(h), int(sys.argv[1]))); con.commit()
        print(f"call insights switched on for {r[0]}")
    con.close()
