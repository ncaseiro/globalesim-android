#!/usr/bin/env python3
"""Order lookup (Ace Doran: Bennett TMS) — main menu and hold line: "If you know the order number you're calling about, enter it now".
Rewrites [gs-holdq] in /etc/asterisk/extensions.conf and adds the X-GS-Order header (the Office shows the order when it rings)."""
import json, re, shutil, sqlite3, sys, time
P = "/etc/asterisk/extensions.conf"

def turn_on(cid):
    """order-patch.py <company id>: switch "enter your order number" on for that company (it can be switched off in the Office settings)."""
    try: db = json.load(open("/etc/gsvoice/gsvoice.json")).get("db") or "/var/lib/gsvoice/gsvoice.db"
    except Exception: db = "/var/lib/gsvoice/gsvoice.db"
    con = sqlite3.connect(db, timeout=10)
    r = con.execute("SELECT name, holdq_json FROM companies WHERE id=?", (cid,)).fetchone()
    if not r: print(f"company {cid} not found"); return
    h = json.loads(r[1] or "{}"); h["ord"] = True
    con.execute("UPDATE companies SET holdq_json=? WHERE id=?", (json.dumps(h), cid)); con.commit()
    print(f"order lookup switched on for {r[0]}" + ("" if h.get("on") else " — NOTE: the hold line itself is OFF; turn it on in Office > Company settings"))

MENU_GREET = (' same => n,Background(${GS_GREET})\n'
              ' same => n,GotoIf($["${GS_IVRORD}" = ""]?ordskip)\n'
              ' same => n,Background(${GS_IVRORD})\n'
              ' same => n(ordskip),NoOp()\n')
MENU_EXT = ('exten => _XXXXXX.,1,ExecIf($["${GS_IVRORDW}" != ""]?Playback(${GS_IVRORDW}))\n'
            ' same => n,AGI(gs-agi.py,ivr,${GS_CO},${EXTEN})\n'
            ' same => n,ExecIf($["${GS_ORDSAY}" != ""]?Playback(${GS_ORDSAY}))\n'
            ' same => n,ExecIf($["${GS_ORDOK}" = "1"]?Set(__GS_ORDHDR=${GS_ORDNUM}))\n'
            ' same => n,Goto(gs-ivr-act,s,1)\n')
def menu_part(s):
    """Main menu: "If you know the order number … enter it now, followed by the pound key" → read the load, ring Dispatch."""
    if "GS_IVRORD" in s: return s, False
    i = s.index("[gs-ivr]\n"); j = s.index(" same => n,Background(${GS_GREET})\n", i)
    s = s[:j] + MENU_GREET + s[j + len(" same => n,Background(${GS_GREET})\n"):]
    k = s.index("exten => t,1,", i)
    return s[:k] + MENU_EXT + s[k:], True

ORDASK = """; Dispatch (its own number, or chosen in the menu), order lookup on: "You've reached Dispatch. If you know the order number …, or stay on the line."
; The load is read back (covered loads: no details; Winchester loads: no rate), then it rings Dispatch as usual.
[gs-ordask]
exten => s,1,Answer()
 same => n,ExecIf($["${GS_ANS}" = ""]?Set(GS_ANS=${EPOCH}))
 same => n,Set(__GS_ORDASKED=1)
 same => n,Set(GS_ORDTRY=0)
 same => n(ask),Read(GS_ORDN,${GS_DORDF},12,,1,6)
 same => n,GotoIf($["${GS_ORDN}" = ""]?out)
 same => n,Set(GS_ORDTRY=$[${GS_ORDTRY} + 1])
 same => n,ExecIf($["${GS_IVRORDW}" != ""]?Playback(${GS_IVRORDW}))
 same => n,AGI(gs-agi.py,hq,dorder,${GS_DEPT},${GS_ORDN})
 same => n,GotoIf($["${GS_ORDOK}" != "1"]?nf)
 same => n,Playback(${GS_ORDSAY})
 same => n,Set(__GS_ORDHDR=${GS_ORDNUM})
 same => n,Goto(out)
 same => n(nf),ExecIf($["${GS_ORDSAY}" != ""]?Playback(${GS_ORDSAY}))
 same => n,GotoIf($[${GS_ORDTRY} < 2]?ask)
 same => n(out),Return()

"""
def dispatch_part(s):
    if "[gs-ordask]" in s: return s, False
    old_d = "[gs-dept]\nexten => s,1,Gosub(gs-holdq,s,1(x${GS_DEPT},${GS_DIAL}))\n"
    old_i = " same => n(dial),Gosub(gs-holdq,s,1(x${GS_DEPT},${GS_DIAL}))\n"
    if old_d not in s or old_i not in s: print("note: Dispatch order question not added (menu layout not recognised)"); return s, False
    s = s.replace(old_d, ORDASK + '[gs-dept]\nexten => s,1,GosubIf($["${GS_DEPTORD}" = "1"]?gs-ordask,s,1)\n same => n,Gosub(gs-holdq,s,1(x${GS_DEPT},${GS_DIAL}))\n', 1)
    s = s.replace(old_i, ' same => n(dial),GosubIf($["${GS_DEPTORD}" = "1"]?gs-ordask,s,1)\n same => n,Gosub(gs-holdq,s,1(x${GS_DEPT},${GS_DIAL}))\n', 1)
    return s, True

DIRECT_OLD = ' same => n,Gosub(gs-holdq,s,1(x${GS_DEPT},${GS_DIALS}))\n'
DIRECT_NEW = ' same => n,GosubIf($["${GS_DEPTORD}" = "1"]?gs-ordask,s,1)\n' + DIRECT_OLD
def direct_part(s):
    """Someone's own direct number: the order question before it rings them."""
    if DIRECT_NEW in s or s.count(DIRECT_OLD) != 1: return s, False
    return s.replace(DIRECT_OLD, DIRECT_NEW, 1), True

ROLL = """; Someone didn't answer (or is on Do not disturb): "Charles is not available. Let me connect you with Dispatch." → Dispatch
; (everyone but them; hold line if they're all busy) → nobody → the person's own voicemail. Set by the phone for Ace Doran (GS_ROLL).
[gs-roll]
exten => s,1,Set(GS_ROLLED=1)
 same => n,Answer()
 same => n,ExecIf($["${GS_ANS}" = ""]?Set(GS_ANS=${EPOCH}))
 same => n,ExecIf($["${GS_ROLLMSG}" != ""]?Playback(${GS_ROLLMSG}))
 same => n,Set(GS_HQVM=)
 same => n,Gosub(gs-holdq,s,1(x${GS_ROLLDEPT},${GS_ROLL}))
 same => n,GotoIf($["${GS_HQVM}" = "1"]?gs-vm,s,1)
 same => n,Dial(${GS_ROLL},20,L(${GS_MAXMS})b(gs-qospre^s^1(${GS_CALLID}^${GS_ROLLTAG}))U(gs-ans^${GS_CALLID}^${GS_ROLLDEPT}))
 same => n,Goto(gs-vm,s,1)

"""
VM_OLD = '[gs-vm]\nexten => s,1,GotoIf($["${GS_VMUSER}" = ""]?none)\n'
VM_NEW = ('[gs-vm]\nexten => s,1,GotoIf($["${GS_ROLL}" != "" & "${GS_ROLLED}" != "1" & "${GS_HQVM}" != "1"]?gs-roll,s,1)\n'
          ' same => n,GotoIf($["${GS_VMUSER}" = ""]?none)\n')
def roll_part(s):
    if "[gs-roll]" in s or VM_OLD not in s: return s, False
    return s.replace(VM_OLD, ROLL + VM_NEW, 1), True

s = open(P).read()
if "GS_HQORD" in s:
    s2, c1 = menu_part(s); s2, c2 = dispatch_part(s2); s2, c3 = direct_part(s2); s2, c4 = roll_part(s2)
    if c1 or c2 or c3 or c4:
        shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S")); open(P, "w").write(s2)
        print("no-answer → Dispatch added" if c4 else "order number question added to the direct numbers" if c3 else ("order number question added to the Dispatch line" if c2 else "order number added to the main menu"))
    else: print("order lookup already installed")
    if sys.argv[1:2] and sys.argv[1].isdigit(): turn_on(int(sys.argv[1]))
    sys.exit(0)
NEW = """; Hold line: the person / department being called is busy → answer, hold music + the owner's announcements, ring through as soon as
; someone is free (first come, first served); after 2 minutes offer "press 1 for a call back". ARG1 = x<department id>, ARG2 = dial string.
; The music plays a little quieter than the spoken messages (GS_HQMV, set in Company settings); the volume is back to normal before ringing.
; Order lookup (GS_HQORD, Ace Doran): the caller can type an order #, hears the load read back, and presses 1 so the person answering sees it.
[gs-holdq]
exten => s,1,AGI(gs-agi.py,hq,start,${ARG1},${ARG2},${GS_CALLID},${CALLERID(num)})
 same => n,GotoIf($["${GS_HQ}" != "1"]?out)
 same => n,Answer()
 same => n,ExecIf($["${GS_ANS}" = ""]?Set(GS_ANS=${EPOCH}))
 same => n,Playback(${GS_HQMSG})
 same => n,GotoIf($["${GS_HQORD}" != "1"]?moh)
 same => n,Set(GS_ORDTRY=0)
 same => n(ord),Read(GS_ORDN,${GS_HQORDF},12,,1,7)
 same => n,GotoIf($["${GS_ORDN}" = ""]?moh)
 same => n,Set(GS_ORDTRY=$[${GS_ORDTRY} + 1])
 same => n,Playback(${GS_HQORDW})
 same => n,AGI(gs-agi.py,hq,order,${GS_HQID},${GS_ORDN})
 same => n,GotoIf($["${GS_ORDOK}" != "1"]?ordnf)
 same => n,Read(GS_ORDK,${GS_ORDSAY},1,,1,7)
 same => n,GotoIf($["${GS_ORDK}" = "1"]?ordyes)
 same => n,GotoIf($["${GS_ORDK}" = "2" & ${GS_ORDTRY} < 3]?ord)
 same => n,Goto(moh)
 same => n(ordyes),AGI(gs-agi.py,hq,orderok,${GS_HQID})
 same => n,Set(__GS_ORDHDR=${GS_ORDNUM})
 same => n,ExecIf($["${GS_ORDTHX}" != ""]?Playback(${GS_ORDTHX}))
 same => n,Goto(moh)
 same => n(ordnf),Playback(${GS_ORDSAY})
 same => n,GotoIf($[${GS_ORDTRY} < 2]?ord)
 same => n(moh),Set(VOLUME(TX)=${GS_HQMV})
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
if not m: print("[gs-holdq] not found"); sys.exit(1)
HDR = ' same => n,ExecIf($["${GS_ORDHDR}" != ""]?Set(PJSIP_HEADER(add,X-GS-Order)=${GS_ORDHDR}))\n'
q = re.search(r"^\[gs-qospre\]\n(?:.*\n)*? same => n,Return\(\)\n", s[m.end():], re.M)
shutil.copy(P, P + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
s = s[:m.start()] + NEW + s[m.end():]
if q and "X-GS-Order" not in s:
    i = s.index("[gs-qospre]"); j = s.index(" same => n,Return()\n", i)
    s = s[:j] + HDR + s[j:]
else: print("note: [gs-qospre] not found — the Office won't get the order # header (everything else works)")
s, _ = menu_part(s); s, _ = dispatch_part(s); s, _ = direct_part(s); s, _ = roll_part(s)
open(P, "w").write(s)
print("order lookup added to the hold line and the main menu")
if sys.argv[1:2] and sys.argv[1].isdigit(): turn_on(int(sys.argv[1]))
