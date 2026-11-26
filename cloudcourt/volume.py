from .store import one,rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS pods(id TEXT PRIMARY KEY,uid TEXT,tenant TEXT,node TEXT,generation INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS tenant_quotas(tenant TEXT PRIMARY KEY,bytes_limit INTEGER,generation INTEGER);
CREATE TABLE IF NOT EXISTS ephemeral_volumes(id TEXT PRIMARY KEY,pod TEXT,pod_uid TEXT,tenant TEXT,node TEXT,bytes_limit INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS usage_samples(id TEXT PRIMARY KEY,volume TEXT,pod_uid TEXT,source TEXT,at INTEGER,bytes INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS usage_cases(volume TEXT PRIMARY KEY,at INTEGER,bytes INTEGER,status TEXT,reason TEXT);
'''

def handle(db,x):
    op=x['op']
    if op=='pod':
        old=one(db,'SELECT * FROM pods WHERE id=?',(x['id'],))
        if old and x['generation']<=old['generation']:return {'decision':'stale_pod'}
        if old and old['uid']!=x['uid']:
            db.execute("UPDATE ephemeral_volumes SET status='orphaned' WHERE pod=? AND pod_uid=? AND status='mounted'",(x['id'],old['uid']))
        db.execute('INSERT INTO pods VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET uid=excluded.uid,tenant=excluded.tenant,node=excluded.node,generation=excluded.generation,status=excluded.status',(x['id'],x['uid'],x['tenant'],x['node'],x['generation'],'active'))
        return {'decision':'pod_bound'}
    if op=='quota':
        old=one(db,'SELECT * FROM tenant_quotas WHERE tenant=?',(x['tenant'],))
        if x['bytes_limit']<0 or old and x['generation']<=old['generation']:return {'decision':'quota_denied'}
        db.execute('INSERT INTO tenant_quotas VALUES(?,?,?) ON CONFLICT(tenant) DO UPDATE SET bytes_limit=excluded.bytes_limit,generation=excluded.generation',(x['tenant'],x['bytes_limit'],x['generation']))
        return {'decision':'quota_bound'}
    if op=='mount':
        pod=one(db,'SELECT * FROM pods WHERE id=?',(x['pod'],))
        quota=one(db,'SELECT * FROM tenant_quotas WHERE tenant=?',(x['tenant'],))
        if not pod or not quota or pod['uid']!=x['pod_uid'] or pod['tenant']!=x['tenant'] or x['bytes_limit']<=0:return {'decision':'mount_denied'}
        committed=one(db,"SELECT COALESCE(SUM(bytes_limit),0) n FROM ephemeral_volumes WHERE tenant=? AND status='mounted'",(x['tenant'],))['n']
        if committed+x['bytes_limit']>quota['bytes_limit']:return {'decision':'quota_exceeded','committed':committed}
        db.execute('INSERT INTO ephemeral_volumes VALUES(?,?,?,?,?,?,?)',(x['id'],x['pod'],x['pod_uid'],x['tenant'],pod['node'],x['bytes_limit'],'mounted'))
        return {'decision':'volume_mounted','committed':committed+x['bytes_limit']}
    if op=='sample':
        v=one(db,'SELECT * FROM ephemeral_volumes WHERE id=?',(x['volume'],))
        p=one(db,'SELECT * FROM pods WHERE id=?',(v['pod'],)) if v else None
        if not v or not p or v['status']!='mounted' or p['uid']!=v['pod_uid'] or x['pod_uid']!=v['pod_uid'] or not 0<=x['bytes']<=v['bytes_limit']:
            return {'decision':'sample_denied'}
        prior=one(db,'SELECT MAX(at) at FROM usage_samples WHERE volume=? AND source=?',(v['id'],x['source']))
        if prior['at'] is not None and x['at']<=prior['at']:return {'decision':'stale_sample'}
        db.execute('INSERT INTO usage_samples VALUES(?,?,?,?,?,?,?)',(x['id'],v['id'],v['pod_uid'],x['source'],x['at'],x['bytes'],'received'))
        same=rows(db,'SELECT * FROM usage_samples WHERE volume=? AND at=?',(v['id'],x['at']))
        values={s['bytes'] for s in same};sources={s['source'] for s in same}
        if len(values)>1:
            status,reason='conflict','source_disagreement'
        elif len(sources)>=2:
            status,reason='confirmed','independent_agreement'
        else:status,reason='waiting','second_source_missing'
        db.execute('INSERT INTO usage_cases VALUES(?,?,?,?,?) ON CONFLICT(volume) DO UPDATE SET at=excluded.at,bytes=excluded.bytes,status=excluded.status,reason=excluded.reason',(v['id'],x['at'],x['bytes'] if status=='confirmed' else 0,status,reason))
        return {'decision':'usage_'+status,'sources':len(sources)}
    if op=='unmount':
        v=one(db,'SELECT * FROM ephemeral_volumes WHERE id=?',(x['volume'],))
        p=one(db,'SELECT * FROM pods WHERE id=?',(v['pod'],)) if v else None
        if not v or v['status']!='mounted' or not p or p['uid']!=v['pod_uid'] or x['pod_uid']!=v['pod_uid']:
            return {'decision':'unmount_denied'}
        db.execute("UPDATE ephemeral_volumes SET status='unmounted' WHERE id=?",(v['id'],))
        return {'decision':'volume_unmounted'}
    return {'decision':'unknown_operation'}
