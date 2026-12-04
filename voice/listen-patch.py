#!/usr/bin/env python3
"""Adds the owner listen-in code (*55 + extension) to /etc/asterisk/extensions.conf on a running server. Safe to run twice."""
import re, shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
if "_*55XXX" in s: print("listen-in already installed"); sys.exit(0)
block = """; Owner listen-in: *55 + extension (e.g. *55703) — silent, listen only, ends when that person's call ends
exten => _*55XXX,1,AGI(gs-agi.py,spy,${CHANNEL(endpoint)},${EXTEN:3})
 same => n,GotoIf($["${GS_OK}" = "1"]?ok)
 same => n,Answer()
 same => n,Playback(${IF($["${GS_WHY}" = "idle"]?vm-nobodyavail:pbx-invalid)})
 same => n,Hangup()
 same => n(ok),Answer()
 same => n,ChanSpy(PJSIP/${GS_SPY}-,qbE)
 same => n,Hangup()
"""
m = re.search(r"^\[from-customer\][^\n]*\n", s, re.M)
if not m: print("could not find [from-customer]"); sys.exit(1)
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
s = s[:m.end()] + block + s[m.end():]
open(P, "w").write(s)
print("listen-in added")
