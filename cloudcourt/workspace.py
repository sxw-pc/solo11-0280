"""Materialize whole layers in a local application workspace on a temporary volume."""
import json
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS workspace_views(
    id TEXT PRIMARY KEY, volume TEXT NOT NULL, pod_uid TEXT NOT NULL, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_files(
    view TEXT NOT NULL, path TEXT NOT NULL, body BLOB NOT NULL, layer TEXT NOT NULL,
    PRIMARY KEY(view, path)
);
'''


def attached(db, volume, uid):
    row = one(db, 'SELECT v.status,p.uid FROM ephemeral_volumes v JOIN pods p ON p.id=v.pod '
                  'WHERE v.id=? AND v.pod_uid=?', (volume, uid))
    return row and row['status'] == 'mounted' and row['uid'] == uid


def apply_layer(tree, layer, edits):
    for edit in edits:
        path = edit['path']
        prefix = path + '/'
        for previous in tuple(tree):
            if previous == path or previous.startswith(prefix):
                del tree[previous]
        if edit['op'] == 'put':
            for previous in tuple(tree):
                if path.startswith(previous + '/'):
                    del tree[previous]
            tree[path] = edit['body'].encode('ascii'), layer
        elif edit['op'] != 'hide':
            raise ValueError('unsupported workspace edit')


def cover(tree, requirements):
    return all((path not in tree if body is None else path in tree and tree[path][0] == body.encode('ascii'))
               for path, body in requirements.items())


def materialize(db, x):
    if not attached(db, x['volume'], x['pod_uid']):
        return {'decision': 'workspace_held', 'reason': 'volume_not_current'}
    if one(db, 'SELECT id FROM workspace_views WHERE id=?', (x['id'],)):
        return {'decision': 'workspace_held', 'reason': 'view_exists'}
    if sorted(x['order']) != sorted(x['layers']):
        return {'decision': 'workspace_held', 'reason': 'invalid_whole_layer_order'}
    policy = x['policies'].get(x['authority'])
    if not policy:
        return {'decision': 'workspace_held', 'reason': 'unknown_authority'}
    tree = {}
    apply_layer(tree, 'base', x['base'])
    for layer in x['order']:
        apply_layer(tree, layer, x['layers'][layer])
    visible = {path: body.decode('ascii') for path, (body, _) in sorted(tree.items())}
    if not cover(tree, policy['required']):
        return {'decision': 'workspace_held', 'reason': 'required_content', 'observed': visible}
    if not cover(tree, x['claim']):
        return {'decision': 'workspace_held', 'reason': 'predicted_content', 'observed': visible}
    receipt = {'decision': 'workspace_published', 'order': x['order'], 'paths': list(visible)}
    db.execute('INSERT INTO workspace_views VALUES(?,?,?,?)',
               (x['id'], x['volume'], x['pod_uid'], json.dumps(receipt, sort_keys=True)))
    db.executemany('INSERT INTO workspace_files VALUES(?,?,?,?)',
                   ((x['id'], path, body, layer) for path, (body, layer) in sorted(tree.items())))
    return receipt


def read(db, x):
    view = one(db, 'SELECT * FROM workspace_views WHERE id=?', (x['id'],))
    if not view or not attached(db, view['volume'], x['pod_uid']) or view['pod_uid'] != x['pod_uid']:
        return {'decision': 'workspace_unavailable'}
    file = one(db, 'SELECT body,layer FROM workspace_files WHERE view=? AND path=?', (x['id'], x['path']))
    if not file:
        return {'decision': 'path_absent'}
    return {'decision': 'file_read', 'body': file['body'].decode('ascii'), 'layer': file['layer']}


def handle(db, x):
    if x['op'] == 'manual':
        return materialize(db, x)
    if x['op'] == 'read':
        return read(db, x)
    return {'decision': 'unknown_operation'}
