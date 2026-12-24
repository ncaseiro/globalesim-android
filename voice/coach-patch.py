#!/usr/bin/env python3
"""Owner listen-in (*55 + ext): keys 4 / 5 / 6 switch between listen, whisper (only the teammate hears) and join (everyone hears)."""
import shutil, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
OLD = "ChanSpy(PJSIP/${GS_SPY}-,qbE)"
NEW = "ChanSpy(PJSIP/${GS_SPY}-,qbEd)"
if NEW in s: print("coaching already installed")
elif OLD in s:
    shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S")); open(P, "w").write(s.replace(OLD, NEW)); print("coaching (listen / whisper / join) added")
else: print("NOTE: listen-in line not found, nothing changed")
