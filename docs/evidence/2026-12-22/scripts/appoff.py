import json,sys,importlib.util
spec=importlib.util.spec_from_file_location('shown','live/shown.py'); s=importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
rows=[json.loads(l) for l in open(sys.argv[1],encoding='utf-8')]
sites=json.load(open(sys.argv[2],encoding='utf-8')); site=sites.get('austin') or sites['sites']['austin']
starts=[r for r in rows if r['kind']=='trial_start']
for r in starts:
    p=r['trial'].split()[-1]
    if not p.startswith('app_off'): continue
    u=r['unit']; t0=s.epoch(r['t'])
    res=next(x for x in rows if x['kind']=='trial_result' and x['trial']==r['trial'] and x['unit']==u)
    t1=s.epoch(res['t'])
    off=next(x for x in rows if x['kind']=='app_send' and x['trial']==r['trial'] and x['unit']==u)
    a=s.epoch(off['t'])
    print('==',u,r['trial'],'plan',r['plan'],'end',round(t1-a,1))
    for x in rows:
        if x.get('unit')==u and x['trial']==r['trial'] and x['kind'] in('ha_call','app_send'):
            print('   ',round(s.epoch(x['t'])-a,1),x['kind'],x.get('service') or x.get('commands'))
    last=None
    for x in rows:
        if x.get('unit')==u and x['kind'] in('get','push') and a-15<s.epoch(x['t'])<t1:
            q=x['rec']; k=(q['power'],q['operationMode'],q.get('updatedAt'),json.dumps(q.get('realValues')))
            if k!=last: print('    rec',round(s.epoch(x['t'])-a,1),k); last=k
    for h in s.history(site,s.CLIMATE[u],t0-1,t1+1):
        print('    HA ',round(s.epoch(h.get('last_updated') or h['last_changed'])-a,1),s.as_seen(h))
