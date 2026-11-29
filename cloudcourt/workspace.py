"""Materialize whole layers in a local application workspace on a temporary volume."""
import json
import re
from .store import one, rows

LAYER_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')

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
            tree[path] = edit['body'].encode('utf-8'), layer
        elif edit['op'] != 'hide':
            raise ValueError('unsupported workspace edit')


def cover(tree, requirements):
    return all((path not in tree if body is None
                else path in tree and tree[path][0] == body.encode('utf-8'))
               for path, body in requirements.items())


def _publish(db, view_id, volume, uid, order, contents):
    """Persist one whole-layer view; contents maps path -> (body bytes, layer)."""
    receipt = {'decision': 'workspace_published', 'order': list(order), 'paths': sorted(contents)}
    db.execute('INSERT INTO workspace_views VALUES(?,?,?,?)',
               (view_id, volume, uid, json.dumps(receipt, sort_keys=True)))
    db.executemany('INSERT INTO workspace_files VALUES(?,?,?,?)',
                   ((view_id, path, body, layer) for path, (body, layer) in sorted(contents.items())))
    return receipt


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
    tree = _compose(x, x['order'])
    visible = {path: body.decode('utf-8') for path, (body, _) in sorted(tree.items())}
    if not cover(tree, policy['required']):
        return {'decision': 'workspace_held', 'reason': 'required_content', 'observed': visible}
    if not cover(tree, x['claim']):
        return {'decision': 'workspace_held', 'reason': 'predicted_content', 'observed': visible}
    return _publish(db, x['id'], x['volume'], x['pod_uid'], x['order'], tree)


def read(db, x):
    view = one(db, 'SELECT * FROM workspace_views WHERE id=?', (x['id'],))
    if not view or not attached(db, view['volume'], x['pod_uid']) or view['pod_uid'] != x['pod_uid']:
        return {'decision': 'workspace_unavailable'}
    file = one(db, 'SELECT body,layer FROM workspace_files WHERE view=? AND path=?', (x['id'], x['path']))
    if not file:
        return {'decision': 'path_absent'}
    return {'decision': 'file_read', 'body': file['body'].decode('utf-8'), 'layer': file['layer']}


def _valid_layout(x):
    if not isinstance(x['base'], list) or not isinstance(x['layers'], dict):
        return False
    if len(x['layers']) > 8 or not all(
            isinstance(layer, str) and LAYER_ID.match(layer)
            and isinstance(edits, list) and len(edits) <= 40
            for layer, edits in x['layers'].items()):
        return False
    for edit in [*x['base'], *(e for edits in x['layers'].values() for e in edits)]:
        if not isinstance(edit, dict) or edit.get('op') not in ('put', 'hide'):
            return False
        path = edit.get('path')
        if not isinstance(path, str) or not path.startswith('/') or path == '/' \
                or any(segment in ('', '.', '..') for segment in path.split('/')[1:]):
            return False
        if edit['op'] == 'put' and not isinstance(edit.get('body'), str):
            return False
    return True


def _valid_policy(policy):
    if not isinstance(policy, dict):
        return False
    required = policy.get('required')
    preferred = policy.get('preferred', [])
    return isinstance(required, dict) and isinstance(preferred, list) and all(
        isinstance(item, list) and len(item) == 2 and isinstance(item[1], str)
        for item in preferred)


def _score(tree, policy):
    """Return how far a whole-layer composition gets against one authority's promise."""
    required = policy['required']
    if not all((path not in tree if body is None
                else path in tree and tree[path][0] == body.encode('utf-8'))
               for path, body in required.items()):
        return None
    preferred = policy.get('preferred', [])
    hits = tuple(1 if path in tree and tree[path][0] == body.encode('utf-8') else 0
                 for path, body in preferred)
    # Maximize how many preferred items are readable, then prefer hits listed earlier.
    return (sum(hits), hits)


def _permutations(items):
    if not items:
        yield ()
        return
    for index, item in enumerate(items):
        for rest in _permutations(items[:index] + items[index + 1:]):
            yield (item,) + rest


def _compose(x, order):
    tree = {}
    apply_layer(tree, 'base', x['base'])
    for layer in order:
        apply_layer(tree, layer, x['layers'][layer])
    return tree


def _whole_layer_order(x, policy):
    """Pick the lexicographically smallest full order that best keeps this authority's promise."""
    judged = []
    for order in _permutations(sorted(x['layers'])):
        score = _score(_compose(x, order), policy)
        if score is not None:
            judged.append((score, order))
    if not judged:
        return None
    best = max(score for score, _ in judged)
    return min(order for score, order in judged if score == best)


def _publish(db, view_id, volume, uid, order, contents):
    """Persist one whole-layer view; contents maps path -> (body bytes, layer)."""
    receipt = {'decision': 'workspace_published', 'order': list(order), 'paths': list(contents)}
    db.execute('INSERT INTO workspace_views VALUES(?,?,?,?)',
               (view_id, volume, uid, json.dumps(receipt, sort_keys=True)))
    db.executemany('INSERT INTO workspace_files VALUES(?,?,?,?)',
                   ((view_id, path, body, layer) for path, (body, layer) in sorted(contents.items())))
    return receipt


def _readback_ok(db, x, tree):
    """Read the real tables back: every byte matches, every promised absence is real."""
    stored = {row['path']: (row['body'], row['layer'])
              for row in rows(db, 'SELECT path,body,layer FROM workspace_files WHERE view=?', (x['id'],))}
    if stored != tree:
        return False
    promised = {**x['policies'][x['authority']]['required'], **x.get('claim', {})}
    for path, body in promised.items():
        got = read(db, {'id': x['id'], 'pod_uid': x['pod_uid'], 'path': path})
        wanted = {'decision': 'path_absent'} if body is None else \
            {'decision': 'file_read', 'body': body, 'layer': stored[path][1]}
        if got != wanted:
            return False
    return True


def auto(db, x):
    if not attached(db, x['volume'], x['pod_uid']):
        return {'decision': 'workspace_held', 'reason': 'volume_not_current'}
    if one(db, 'SELECT id FROM workspace_views WHERE id=?', (x['id'],)):
        return {'decision': 'workspace_held', 'reason': 'view_exists'}
    if 'order' in x:
        return {'decision': 'workspace_held', 'reason': 'unexpected_manual_order'}
    policy = x['policies'].get(x['authority'])
    if not _valid_policy(policy):
        return {'decision': 'workspace_held', 'reason': 'unknown_authority'}
    if not _valid_layout(x):
        return {'decision': 'workspace_held', 'reason': 'invalid_layer_edits'}
    order = _whole_layer_order(x, policy)
    if order is None:
        return {'decision': 'workspace_held', 'reason': 'required_content'}
    tree = _compose(x, order)
    # A dry prediction must still satisfy the ticket's full claim before anything is signed.
    if not cover(tree, x.get('claim', {})):
        return {'decision': 'workspace_held', 'reason': 'predicted_content',
                'observed': {path: body.decode('utf-8') for path, (body, _) in sorted(tree.items())}}
    # run() already holds one BEGIN IMMEDIATE: publication, readback and the receipt are atomic.
    receipt = _publish(db, x['id'], x['volume'], x['pod_uid'], order, tree)
    if not _readback_ok(db, x, tree):
        # Raising out of run() rolls back the publication and every written file together.
        raise RuntimeError('workspace readback mismatch')
    return receipt


def handle(db, x):
    if x['op'] == 'manual':
        return materialize(db, x)
    if x['op'] == 'auto':
        return auto(db, x)
    if x['op'] == 'read':
        return read(db, x)
    return {'decision': 'unknown_operation'}
