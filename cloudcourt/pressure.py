from .store import one,rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS node_disks(node TEXT PRIMARY KEY,disk_uid TEXT,generation INTEGER,capacity INTEGER,base_used INTEGER,threshold INTEGER,min_duration INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS disk_samples(id TEXT PRIMARY KEY,node TEXT,disk_uid TEXT,generation INTEGER,at INTEGER,free INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS pressure_windows(id TEXT PRIMARY KEY,node TEXT,disk_uid TEXT,start INTEGER,ends INTEGER,free INTEGER,status TEXT,reason TEXT);
CREATE TABLE IF NOT EXISTS reclaim_receipts(id TEXT PRIMARY KEY,node TEXT,volume TEXT,bytes INTEGER,at INTEGER,receipt TEXT,status TEXT);
'''

def free_bytes(db,node):
    disk=one(db,'SELECT * FROM node_disks WHERE node=?',(node,))
    if not disk:return None
    usage=one(db,"SELECT COALESCE(SUM(c.bytes),0) n FROM usage_cases c JOIN ephemeral_volumes v ON v.id=c.volume WHERE v.node=? AND v.status IN ('mounted','orphaned') AND c.status='confirmed'",(node,))['n']
    reclaimed=one(db,"SELECT COALESCE(SUM(r.bytes),0) n FROM reclaim_receipts r JOIN ephemeral_volumes v ON v.id=r.volume WHERE r.node=? AND r.status='accepted' AND v.status='mounted'",(node,))['n']
    return disk['capacity']-disk['base_used']-usage+reclaimed

def uncertain(db,node):
    return bool(one(db,"SELECT 1 FROM ephemeral_volumes v LEFT JOIN usage_cases c ON c.volume=v.id WHERE v.node=? AND v.status IN ('mounted','orphaned') AND (c.status IS NULL OR c.status<>'confirmed')",(node,)))

def handle(db,x):
    op=x['op']
    if op=='disk':
        old=one(db,'SELECT * FROM node_disks WHERE node=?',(x['node'],))
        if x['capacity']<=0 or not 0<=x['base_used']<=x['capacity'] or x['threshold']<0 or x['min_duration']<1 or old and x['generation']<=old['generation']:
            return {'decision':'disk_denied'}
        db.execute('INSERT INTO node_disks VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node) DO UPDATE SET disk_uid=excluded.disk_uid,generation=excluded.generation,capacity=excluded.capacity,base_used=excluded.base_used,threshold=excluded.threshold,min_duration=excluded.min_duration,status=excluded.status',(x['node'],x['disk_uid'],x['generation'],x['capacity'],x['base_used'],x['threshold'],x['min_duration'],'active'))
        if old and old['disk_uid']!=x['disk_uid']:
            db.execute("UPDATE pressure_windows SET status='review',reason='disk_replaced' WHERE node=? AND status='pressure'",(x['node'],))
        return {'decision':'disk_recorded'}
    if op=='disk-sample':
        d=one(db,'SELECT * FROM node_disks WHERE node=?',(x['node'],))
        if not d or d['disk_uid']!=x['disk_uid'] or d['generation']!=x['generation'] or x['free']<0:return {'decision':'sample_denied'}
        prior=one(db,'SELECT MAX(at) at FROM disk_samples WHERE node=? AND disk_uid=?',(x['node'],x['disk_uid']))
        if prior['at'] is not None and x['at']<=prior['at']:return {'decision':'stale_disk_sample'}
        pending=one(db,"SELECT COALESCE(SUM(bytes),0) n FROM reclaim_receipts WHERE node=? AND status='pending' AND at<=?",(x['node'],x['at']))['n']
        status='trusted' if not uncertain(db,x['node']) and x['free']==free_bytes(db,x['node'])+pending else 'disputed'
        db.execute('INSERT INTO disk_samples VALUES(?,?,?,?,?,?,?)',(x['id'],x['node'],x['disk_uid'],x['generation'],x['at'],x['free'],status))
        if status=='trusted' and pending:
            db.execute("UPDATE reclaim_receipts SET status='accepted' WHERE node=? AND status='pending' AND at<=?",(x['node'],x['at']))
        return {'decision':'sample_'+status}
    if op=='pressure-evaluate':
        d=one(db,'SELECT * FROM node_disks WHERE node=?',(x['node'],))
        if not d or x['ends']<=x['start']:return {'decision':'window_denied'}
        if uncertain(db,x['node']):return {'decision':'usage_uncertain'}
        samples=rows(db,"SELECT * FROM disk_samples WHERE node=? AND disk_uid=? AND generation=? AND status='trusted' AND at BETWEEN ? AND ? ORDER BY at",(d['node'],d['disk_uid'],d['generation'],x['start'],x['ends']))
        disputed=one(db,"SELECT 1 FROM disk_samples WHERE node=? AND disk_uid=? AND generation=? AND status='disputed' AND at BETWEEN ? AND ?",(d['node'],d['disk_uid'],d['generation'],x['start'],x['ends']))
        free=free_bytes(db,d['node'])
        if disputed:status='review';reason='disk_evidence_conflict'
        elif free>=d['threshold']:status='relieved';reason='space_sufficient'
        elif len(samples)<2 or samples[-1]['at']-samples[0]['at']<d['min_duration']:
            status='transient';reason='duration_unproven'
        elif any(s['free']>=d['threshold'] for s in samples):status='transient';reason='interrupted_low_window'
        else:status='pressure';reason='sustained_low_space'
        db.execute('INSERT INTO pressure_windows VALUES(?,?,?,?,?,?,?,?)',(x['id'],d['node'],d['disk_uid'],x['start'],x['ends'],free,status,reason))
        return {'decision':status,'free':free}
    if op=='reclaim':
        v=one(db,'SELECT * FROM ephemeral_volumes WHERE id=?',(x['volume'],))
        c=one(db,'SELECT * FROM usage_cases WHERE volume=?',(x['volume'],))
        if not v or not c or v['node']!=x['node'] or v['status']!='mounted' or c['status']!='confirmed' or not x.get('receipt') or x['bytes']<=0:return {'decision':'reclaim_denied'}
        prior=one(db,"SELECT COALESCE(SUM(bytes),0) n FROM reclaim_receipts WHERE volume=? AND status IN ('accepted','pending')",(v['id'],))['n']
        if prior+x['bytes']>c['bytes']:return {'decision':'reclaim_exceeds_usage'}
        db.execute('INSERT INTO reclaim_receipts VALUES(?,?,?,?,?,?,?)',(x['id'],x['node'],v['id'],x['bytes'],x['at'],x['receipt'],'pending'))
        return {'decision':'reclaim_pending','free':free_bytes(db,x['node'])}
    return {'decision':'unknown_operation'}
