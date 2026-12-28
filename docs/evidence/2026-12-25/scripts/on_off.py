# every turn-on: what the next adapter report says, and how long after
import re,glob,sys
from datetime import datetime
P=lambda s: datetime.strptime(s,'%H:%M:%S.%f')
for f in sorted(glob.glob(sys.argv[1])):
    rows={}
    ons=[]
    for l in open(f,encoding='utf-8',errors='replace'):
        m=re.match(r'(\S+) \[(\S+) (.*?)\] (\S+) (.*)',l)
        if not m: continue
        t,u,tr,k,rest=m.groups()
        if k=='ha_call' and ('service=turn_on' in rest or ("'hvac_mode': 'heat_cool'" in rest)):
            a=re.search(r't0=([\d.]+) t1=([\d.]+)',rest)
            ons.append((t,u,tr,'turn_on' if 'turn_on' in rest else 'set+mode',float(a[2])-float(a[1]) if a else 0))
        if k in('push','get'):
            m2=re.search(r'mode=(\S+) .*?real=(\{.*?\}) upd=(\S+)',rest)
            if m2: rows.setdefault(u,[]).append((t,k,m2[1],m2[2],m2[3]))
    for t,u,tr,kind,d in ons:
        seen=[];last=None
        prev=[r for r in rows.get(u,[]) if r[0]<t]
        if not prev or prev[-1][2]!='off' and kind!='turn_on': continue
        for r in rows.get(u,[]):
            if r[4]=='-' : continue
            try: dt=(P(r[4])-P(t)).total_seconds()+d
            except ValueError: continue
            if 0<=dt<130 and (r[2],r[4])!=last:
                last=(r[2],r[4]); seen.append(f'{r[2]}@{dt:.1f}')
        s=[x for i,x in enumerate(seen) if i==0 or x.split('@')[0]!=seen[i-1].split('@')[0]]
        print(tr,u,kind,s[:8])
