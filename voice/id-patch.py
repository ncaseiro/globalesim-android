#!/usr/bin/env python3
"""GlobaleSIM ID calls: type a 7-digit GlobaleSIM ID on the keypad and it rings (free, app to app). Adds/updates it in [from-customer]."""
import re, shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
if "exten => _XXXXXXX,1,AGI(gs-agi.py,free," in s: print("ID calls already installed"); sys.exit(0)
BLOCK = """; GlobaleSIM ID call: type the 7-digit ID on the keypad (or 77 + ID). App to app — no carrier, no minutes.
; Blocked callers and accounts with 3+ spam reports are refused.
exten => _77XXXXXXX,1,Goto(from-customer,${EXTEN:2},1)
exten => _XXXXXXX,1,AGI(gs-agi.py,free,${CHANNEL(endpoint)},${EXTEN})
 same => n,GotoIf($["${GS_OK}" = "1"]?ok)
 same => n,Playback(ss-noservice)
 same => n,Hangup()
 same => n(ok),Set(CALLERID(name)=${GS_CNAME})
 same => n,Set(CALLERID(num)=${GS_CNUM})
 same => n,Gosub(gs-pushwait,s,1(GS_DIALS))
 same => n,Dial(${GS_DIALS},40)
 same => n,Playback(vm-nobodyavail)
 same => n,Hangup()
"""
old = re.search(r"^; GlobaleSIM Free: app-to-app call.*?\n(?=exten => _NXXNXXXXXX,1,Goto\(from-customer)", s, re.M | re.S)
if old: s = s[:old.start()] + BLOCK + s[old.end():]
else:
    anchor = "exten => _NXXNXXXXXX,1,Goto(from-customer,1${EXTEN},1)"
    if s.count(anchor) != 1: print("could not find the place in [from-customer] — nothing changed"); sys.exit(1)
    if "[gs-pushwait]" not in s: print("[gs-pushwait] missing — nothing changed"); sys.exit(1)
    s = s.replace(anchor, BLOCK + anchor)
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
open(P, "w").write(s)
print("ID calls added")
