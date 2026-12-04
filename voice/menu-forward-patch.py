# One-time dialplan patch (safe to run again): phone menu "forward to a phone number" + greeting-only menus (Business Number)
import shutil,sys
p='/etc/asterisk/extensions.conf'; s=open(p).read(); orig=s; done=[]
def block(name):
    i=s.index('['+name+']'); j=s.find('\n[',i+5); j=len(s) if j<0 else j; return i,j
if '"${GS_ACT}" = "out"' not in s:
    i,j=block('gs-ivr-act'); blk=s[i:j]
    a=' same => n,GotoIf($["${GS_ACT}" = "dial"]?dial)\n'; b=' same => n,Goto(gs-ivr,s,menu)\n'
    assert a in blk and b in blk
    blk=blk.replace(a, a+' same => n,GotoIf($["${GS_ACT}" = "out"]?out)\n',1)
    blk=blk.replace(b, b+' same => n(out),Set(CALLERID(num)=${GS_CID})\n same => n,Dial(PJSIP/${DIALPFX}${GS_NUM}@carrier,40,U(gs-outans^${GS_XCALL}^${GS_XMAX}))\n same => n,Goto(gs-vm,s,1)\n',1)
    s=s[:i]+blk+s[j:]; done.append('menu forward')
if 'GS_IVRNOW' not in s:
    i,j=block('gs-ivr'); blk=s[i:j]
    a=' same => n,Background(${GS_GREET})\n same => n,WaitExten(6)\n'
    assert a in blk
    blk=blk.replace(a,' same => n,Background(${GS_GREET})\n same => n,GotoIf($["${GS_IVRNOW}" = "1"]?now)\n same => n,WaitExten(6)\n same => n(now),AGI(gs-agi.py,ivr,${GS_CO},t)\n same => n,Goto(gs-ivr-act,s,1)\n',1)
    s=s[:i]+blk+s[j:]; done.append('greeting-only menu')
if s!=orig: shutil.copy(p,p+'.bak-menu'); open(p,'w').write(s)
print(('installed: '+', '.join(done)) if done else 'menu forward already installed')
