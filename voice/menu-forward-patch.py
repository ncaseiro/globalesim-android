import re,shutil,sys
p='/etc/asterisk/extensions.conf'; s=open(p).read()
if '"${GS_ACT}" = "out"' in s: print('menu forward already installed'); sys.exit()
i=s.index('[gs-ivr-act]'); j=s.index('\n[',i+5); blk=s[i:j]
a=' same => n,GotoIf($["${GS_ACT}" = "dial"]?dial)\n'
b=' same => n,Goto(gs-ivr,s,menu)\n'
assert a in blk and b in blk
blk=blk.replace(a, a+' same => n,GotoIf($["${GS_ACT}" = "out"]?out)\n',1)
blk=blk.replace(b, b+' same => n(out),Set(CALLERID(num)=${GS_CID})\n same => n,Dial(PJSIP/${DIALPFX}${GS_NUM}@carrier,40,U(gs-outans^${GS_XCALL}^${GS_XMAX}))\n same => n,Goto(gs-vm,s,1)\n',1)
shutil.copy(p,p+'.bak-menu'); open(p,'w').write(s[:i]+blk+s[j:]); print('menu forward installed')
