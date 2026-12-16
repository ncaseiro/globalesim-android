#!/usr/bin/env python3
"""Business lines: the phone app rings 10 s after the desk phone and the computer, and not after hours — adds [gs-appdelay]."""
import shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
if "[gs-appdelay]" in s: print("app delay already installed"); sys.exit(0)
BLOCK = """
; A company line's phone app: rings 10 seconds after the desk phone and the computer (only if nobody picked up yet),
; never after hours or on Do not disturb (gs-agi.py appwake decides, and wakes an iPhone first).
[gs-appdelay]
exten => _[0-9A-Za-z].,1,Wait(10)
 same => n,AGI(gs-agi.py,appwake,${EXTEN})
 same => n,GotoIf($["${GS_APPDIAL}" = ""]?none)
 same => n,Dial(${GS_APPDIAL})
 same => n(none),Hangup()
"""
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
open(P, "w").write(s.rstrip("\n") + "\n" + BLOCK)
print("app rings 10 s later (business lines)")
