#!/usr/bin/env python3
"""Hold line: play the hold music a little quieter than the spoken messages. Rewrites [gs-holdq] in /etc/asterisk/extensions.conf."""
import re, shutil, sys, time
P = "/etc/asterisk/extensions.conf"
s = open(P).read()
if "GS_HQMV" in s: print("hold music volume already installed"); sys.exit(0)
NEW = """; Hold line: the person / department being called is busy → answer, hold music + the owner's announcements, ring through as soon as
; someone is free (first come, first served); after 2 minutes offer "press 1 for a call back". ARG1 = x<department id>, ARG2 = dial string.
; The music plays a little quieter than the spoken messages (GS_HQMV, set in Company settings); the volume is back to normal before ringing.
[gs-holdq]
exten => s,1,AGI(gs-agi.py,hq,start,${ARG1},${ARG2},${GS_CALLID},${CALLERID(num)})
 same => n,GotoIf($["${GS_HQ}" != "1"]?out)
 same => n,Answer()
 same => n,ExecIf($["${GS_ANS}" = ""]?Set(GS_ANS=${EPOCH}))
 same => n,Playback(${GS_HQMSG})
 same => n,Set(VOLUME(TX)=${GS_HQMV})
 same => n,StartMusicOnHold(${GS_MOH})
 same => n(loop),Wait(3)
 same => n,AGI(gs-agi.py,hq,poll,${GS_HQID})
 same => n,GotoIf($["${GS_HQGO}" = "1"]?go)
 same => n,GotoIf($["${GS_HQVM}" = "1"]?go)
 same => n,GotoIf($["${GS_HQOFFERNOW}" = "1"]?offer)
 same => n,GotoIf($["${GS_HQANN}" != ""]?ann)
 same => n,Goto(loop)
 same => n(ann),StopMusicOnHold()
 same => n,Set(VOLUME(TX)=0)
 same => n,Playback(${GS_HQANN})
 same => n,Set(VOLUME(TX)=${GS_HQMV})
 same => n,StartMusicOnHold(${GS_MOH})
 same => n,Goto(loop)
 same => n(offer),StopMusicOnHold()
 same => n,Set(VOLUME(TX)=0)
 same => n,Read(GS_HQK,${GS_HQOFFERF},1,,1,5)
 same => n,GotoIf($["${GS_HQK}" = "1"]?cb)
 same => n,Set(VOLUME(TX)=${GS_HQMV})
 same => n,StartMusicOnHold(${GS_MOH})
 same => n,Goto(loop)
 same => n(cb),AGI(gs-agi.py,hq,callback,${GS_HQID})
 same => n,Playback(${GS_HQCBF})
 same => n,Hangup()
 same => n(go),StopMusicOnHold()
 same => n,Set(VOLUME(TX)=0)
 same => n(out),Return()
exten => h,1,AGI(gs-agi.py,hq,gone,${GS_HQID})

"""
m = re.search(r"^; Hold line: the person / department.*?(?=^; A department's own direct number|^\[gs-dept\])", s, re.M | re.S)
if not m: print("[gs-holdq] not found — run holdq-patch.py first"); sys.exit(1)
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
s = s[:m.start()] + NEW + s[m.end():]
open(P, "w").write(s)
print("hold music volume added")
