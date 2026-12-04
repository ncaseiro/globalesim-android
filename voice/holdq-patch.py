#!/usr/bin/env python3
"""Hold line (busy → hold music, ring through when free, callback offer): adds [gs-holdq] to /etc/asterisk/extensions.conf
and hooks it in before ringing a person or department. Safe to run twice; keeps a backup."""
import re, shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
if "[gs-holdq]" in s: print("hold line already installed"); sys.exit(0)
BLOCK = """; Hold line: the person / department being called is busy → answer, hold music + the owner's announcements, ring through as soon as
; someone is free (first come, first served); after 2 minutes offer "press 1 for a call back". ARG1 = x<department id>, ARG2 = dial string.
[gs-holdq]
exten => s,1,AGI(gs-agi.py,hq,start,${ARG1},${ARG2},${GS_CALLID},${CALLERID(num)})
 same => n,GotoIf($["${GS_HQ}" != "1"]?out)
 same => n,Answer()
 same => n,ExecIf($["${GS_ANS}" = ""]?Set(GS_ANS=${EPOCH}))
 same => n,Playback(${GS_HQMSG})
 same => n,StartMusicOnHold(${GS_MOH})
 same => n(loop),Wait(3)
 same => n,AGI(gs-agi.py,hq,poll,${GS_HQID})
 same => n,GotoIf($["${GS_HQGO}" = "1"]?go)
 same => n,GotoIf($["${GS_HQVM}" = "1"]?go)
 same => n,GotoIf($["${GS_HQOFFERNOW}" = "1"]?offer)
 same => n,GotoIf($["${GS_HQANN}" != ""]?ann)
 same => n,Goto(loop)
 same => n(ann),StopMusicOnHold()
 same => n,Playback(${GS_HQANN})
 same => n,StartMusicOnHold(${GS_MOH})
 same => n,Goto(loop)
 same => n(offer),StopMusicOnHold()
 same => n,Read(GS_HQK,${GS_HQOFFERF},1,,1,5)
 same => n,GotoIf($["${GS_HQK}" = "1"]?cb)
 same => n,StartMusicOnHold(${GS_MOH})
 same => n,Goto(loop)
 same => n(cb),AGI(gs-agi.py,hq,callback,${GS_HQID})
 same => n,Playback(${GS_HQCBF})
 same => n,Hangup()
 same => n(go),StopMusicOnHold()
 same => n(out),Return()
exten => h,1,AGI(gs-agi.py,hq,gone,${GS_HQID})

"""
def section(name):
    m = re.search(r"^\[" + re.escape(name) + r"\][^\n]*\n", s, re.M)
    if not m: return None, None
    n = re.search(r"^\[", s[m.end():], re.M)
    return m.end(), (m.end() + n.start()) if n else len(s)
done = []
def hook(sec, pattern, varname, dept_var="GS_DEPT"):
    global s
    a, b = section(sec)
    if a is None: print("  ! section", sec, "not found"); return
    body = s[a:b]
    m = re.search(pattern, body, re.M)
    if not m: print("  ! no ring step found in", sec); return
    line = m.group(0)
    label = "(dial)" if line.startswith(" same => n(dial)") else ""
    first = line.startswith("exten => s,1,")
    head = ("exten => s,1," if first else " same => n" + label + ",")
    new = (head + "Gosub(gs-holdq,s,1(x${" + dept_var + "},${" + varname + "}))\n"
           + ' same => n,GotoIf($["${GS_HQVM}" = "1"]?gs-vm,s,1)\n'
           + " same => n,Gosub(gs-pushwait,s,1(" + varname + "))")
    s = s[:a] + body[:m.start()] + new + body[m.end():] + s[b:]
    done.append(sec)
hook("from-carrier", r"^ same => n,Gosub\(gs-pushwait,s,1\(GS_DIALS\)\)$", "GS_DIALS")
hook("gs-ivr-act", r"^ same => n\(dial\),Gosub\(gs-pushwait,s,1\(GS_DIAL\)\)$", "GS_DIAL")
hook("gs-dept", r"^exten => s,1,Gosub\(gs-pushwait,s,1\(GS_DIAL\)\)$", "GS_DIAL")
a, _ = section("gs-dept")
if a is None: print("could not place [gs-holdq]"); sys.exit(1)
i = s.rfind("\n[gs-dept]", 0, a) + 1
while True:                                   # keep the department's comment lines right above [gs-dept]
    j = s.rfind("\n", 0, i - 1) + 1
    if s[j:i].startswith(";"): i = j
    else: break
s = s[:i] + BLOCK + s[i:]
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
open(P, "w").write(s)
print("hold line added (" + ", ".join(done) + ")")
