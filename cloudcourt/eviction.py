from itertools import combinations
from .store import one,rows
from .pressure import free_bytes,uncertain

SCHEMA='''
CREATE TABLE IF NOT EXISTS tenant_guarantees(id TEXT PRIMARY KEY,tenant TEXT,node TEXT,start INTEGER,expires INTEGER,bytes INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS eviction_plans(id TEXT PRIMARY KEY,node TEXT,window TEXT,at INTEGER,required INTEGER,predicted INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS eviction_targets(plan TEXT,volume TEXT,pod_uid TEXT,bytes INTEGER,protected INTEGER,status TEXT,PRIMARY KEY(plan,volume));
CREATE TABLE IF NOT EXISTS loss_cases(id TEXT PRIMARY KEY,plan TEXT,volume TEXT,tenant TEXT,owner TEXT,bytes INTEGER,at INTEGER,recovery_due INTEGER,status TEXT);
'''

def guarantee(db,volume,at):
    return one(db,"SELECT * FROM tenant_guarantees WHERE tenant=? AND node=? AND status='active' AND start<=? AND expires>? AND bytes>=? ORDER BY expires DESC LIMIT 1",(volume['tenant'],volume['node'],at,at,volume['bytes_limit']))

def handle(db,x):
    op=x['op']
    if op=='guarantee':
        if x['expires']<=x['start'] or x['bytes']<=0:return {'decision':'guarantee_denied'}
        db.execute('INSERT INTO tenant_guarantees VALUES(?,?,?,?,?,?,?)',(x['id'],x['tenant'],x['node'],x['start'],x['expires'],x['bytes'],'active'))
        return {'decision':'guarantee_active'}
    if op=='eviction-plan':
        w=one(db,'SELECT * FROM pressure_windows WHERE id=?',(x['window'],))
        d=one(db,'SELECT * FROM node_disks WHERE node=?',(x['node'],))
        if not w or not d or w['node']!=x['node'] or w['disk_uid']!=d['disk_uid'] or w['status']!='pressure' or x['at']<w['ends']:
            return {'decision':'plan_denied'}
        latest=one(db,'SELECT id FROM pressure_windows WHERE node=? ORDER BY rowid DESC LIMIT 1',(x['node'],))
        if latest['id']!=w['id']:return {'decision':'window_superseded'}
        disk_sample=one(db,'SELECT MAX(at) at FROM disk_samples WHERE node=?',(x['node'],))
        if disk_sample['at'] is not None and disk_sample['at']>w['ends']:return {'decision':'window_superseded'}
        if uncertain(db,x['node']):return {'decision':'usage_uncertain'}
        free=free_bytes(db,x['node']);required=d['threshold']-free
        if required<=0:return {'decision':'pressure_already_relieved'}
        volumes=rows(db,"SELECT v.*,c.bytes measured FROM ephemeral_volumes v JOIN usage_cases c ON c.volume=v.id JOIN pods p ON p.id=v.pod WHERE v.node=? AND v.status='mounted' AND c.status='confirmed' AND p.uid=v.pod_uid ORDER BY v.id",(x['node'],))
        if len(volumes)>16:return {'decision':'too_many_candidates'}
        candidates=[]
        for v in volumes:
            reclaimed=one(db,"SELECT COALESCE(SUM(bytes),0) n FROM reclaim_receipts WHERE volume=? AND status='accepted'",(v['id'],))['n']
            remaining=v['measured']-reclaimed
            if remaining>0:candidates.append((v,remaining,bool(guarantee(db,v,x['at']))))
        options=[]
        for size in range(1,len(candidates)+1):
            for combo in combinations(candidates,size):
                released=sum(v[1] for v in combo)
                if released>=required:
                    score=(sum(v[2] for v in combo),len(combo),released-required,tuple(v[0]['id'] for v in combo))
                    options.append((score,combo))
        if not options:return {'decision':'insufficient_reclaimable','required':required}
        _,best=min(options,key=lambda x:x[0])
        db.execute('INSERT INTO eviction_plans VALUES(?,?,?,?,?,?,?)',(x['id'],x['node'],w['id'],x['at'],required,sum(v[1] for v in best),'pending'))
        for volume,remaining,protected in best:
            db.execute('INSERT INTO eviction_targets VALUES(?,?,?,?,?,?)',(x['id'],volume['id'],volume['pod_uid'],remaining,int(protected),'planned'))
        return {'decision':'eviction_planned','targets':[v[0]['id'] for v in best],'required':required,'protected':sum(v[2] for v in best)}
    if op=='eviction-execute':
        p=one(db,'SELECT * FROM eviction_plans WHERE id=?',(x['plan'],))
        t=one(db,'SELECT * FROM eviction_targets WHERE plan=? AND volume=?',(x['plan'],x['volume']))
        v=one(db,'SELECT * FROM ephemeral_volumes WHERE id=?',(x['volume'],))
        if not p or p['status'] not in ('pending','partial') or not t or t['status']!='planned' or not v or v['status']!='mounted' or v['pod_uid']!=t['pod_uid'] or not x.get('receipt') or x['at']<p['at']:
            return {'decision':'execution_denied'}
        if uncertain(db,p['node']):return {'decision':'usage_uncertain'}
        disk=one(db,'SELECT * FROM node_disks WHERE node=?',(p['node'],))
        window=one(db,'SELECT * FROM pressure_windows WHERE id=?',(p['window'],))
        latest=one(db,'SELECT id FROM pressure_windows WHERE node=? ORDER BY rowid DESC LIMIT 1',(p['node'],))
        disk_sample=one(db,'SELECT MAX(at) at FROM disk_samples WHERE node=?',(p['node'],))
        if not disk or not window or window['disk_uid']!=disk['disk_uid'] or window['status']!='pressure' or latest['id']!=window['id'] or disk_sample['at'] is not None and disk_sample['at']>window['ends'] or free_bytes(db,p['node'])>=disk['threshold']:
            return {'decision':'pressure_stale'}
        if disk['threshold']-free_bytes(db,p['node'])>p['predicted']:
            return {'decision':'plan_insufficient'}
        db.execute("UPDATE eviction_targets SET status='executed' WHERE plan=? AND volume=?",(p['id'],v['id']))
        db.execute("UPDATE ephemeral_volumes SET status='evicted' WHERE id=?",(v['id'],))
        db.execute('INSERT INTO loss_cases VALUES(?,?,?,?,?,?,?,?,?)',(x['id'],p['id'],v['id'],v['tenant'],'platform' if t['protected'] else 'tenant',t['bytes'],x['at'],x['at']+30,'open'))
        remaining=one(db,"SELECT COUNT(*) n FROM eviction_targets WHERE plan=? AND status='planned'",(p['id'],))['n']
        db.execute('UPDATE eviction_plans SET status=? WHERE id=?',('partial' if remaining else 'executed',p['id']))
        return {'decision':'eviction_executed','owner':'platform' if t['protected'] else 'tenant','remaining':remaining,'free':free_bytes(db,p['node'])}
    if op=='eviction-review':
        p=one(db,'SELECT * FROM eviction_plans WHERE id=?',(x['plan'],))
        d=one(db,'SELECT * FROM node_disks WHERE node=?',(p['node'],)) if p else None
        if not p or p['status']!='executed':return {'decision':'review_denied'}
        free=free_bytes(db,p['node']);status='resolved' if free>=d['threshold'] else 'still_pressured'
        db.execute('UPDATE eviction_plans SET status=? WHERE id=?',(status,p['id']))
        return {'decision':status,'free':free}
    return {'decision':'unknown_operation'}
