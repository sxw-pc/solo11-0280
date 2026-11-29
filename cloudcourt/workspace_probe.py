"""Cold-check the bytes of whole-layer workspace compositions."""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from .store import connect, replay, run

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'

# A three-layer ticket that swaps files and directories and rebuilds later paths:
# L1 turns the base file /var/blob into a directory, L2 turns it back into a file,
# L3 makes it a directory again; /app follows file -> rebuilt child -> hidden.
THIRD_CASE = {
    'base': [
        {'op': 'put', 'path': '/app/config', 'body': 'base'},
        {'op': 'put', 'path': '/var/blob', 'body': 'base-blob'},
        {'op': 'put', 'path': '/work/keep', 'body': 'keep'},
    ],
    'layers': {
        'L1': [
            {'op': 'put', 'path': '/app', 'body': 'app-file'},
            {'op': 'put', 'path': '/var/blob/deep', 'body': 'l1-deep'},
        ],
        'L2': [
            {'op': 'put', 'path': '/app/config', 'body': 'l2'},
            {'op': 'put', 'path': '/var/blob', 'body': 'l2-blob'},
        ],
        'L3': [
            {'op': 'put', 'path': '/var/blob/deep', 'body': 'l3-deep'},
            {'op': 'hide', 'path': '/app'},
            {'op': 'put', 'path': '/logs/report', 'body': 'ready'},
        ],
    },
    'policies': {
        'desk': {
            'required': {'/work/keep': 'keep', '/app': None, '/app/config': None},
            'preferred': [['/var/blob/deep', 'l3-deep'], ['/logs/report', 'ready']],
        },
    },
}


def seed(path):
    with closing(connect(path)) as db:
        for step in json.loads((FIXTURES / 'volume-normal.json').read_text(encoding='utf-8')):
            run(db, step['command'], step['input'])


def floor(path, replacement_uid='u1'):
    with closing(connect(path)) as db:
        return run(db, 'volume', dict(op='pod', id='p1', uid=replacement_uid, node='n',
                                      tenant='t1', generation=2, event_id='rollover'))


def cold_reads(path, uid, names=('/cfg/limits', '/scratch/report', '/work/keep', '/tmp/dirty')):
    with closing(connect(path)) as db:
        cold = {name: run(db, 'workspace', dict(op='read', id='ws', pod_uid=uid, path=name,
                                                event_id=f'cold-{number}'))
                for number, name in enumerate(names)}
        source = db.execute('SELECT status FROM ephemeral_volumes WHERE id=?', ('v1',)).fetchone()['status']
        views = db.execute('SELECT COUNT(*) n FROM workspace_views').fetchone()['n']
    return cold, source, views


def scenario(path, authority, order, claim, replacement_uid='u1', recheck=False):
    seed(path)
    rollover = floor(path, replacement_uid)
    case = json.loads((FIXTURES / 'workspace-layers.json').read_text(encoding='utf-8'))
    with closing(connect(path)) as db:
        outcome = run(db, 'workspace', dict(case, op='manual', id='ws', authority=authority,
                                            event_id='build-view', volume='v1', pod_uid='u1',
                                            order=order, claim=claim))
    cold, source, views = cold_reads(path, 'u1')
    duplicate = None
    if recheck:
        # A repeated confirmation with new identity must not publish a second view.
        with closing(connect(path)) as db:
            duplicate = run(db, 'workspace', dict(case, op='manual', id='ws', authority=authority,
                                                  event_id='build-view-again', volume='v1',
                                                  pod_uid='u1', order=order, claim=claim))
    cold, source, views = cold_reads(path, 'u1')
    return {'native': rollover, 'volume_status': source, 'outcome': outcome,
            'cold': cold, 'views': views, 'duplicate': duplicate, 'replay': replay(path)}


def auto_scenario(path, authority, claim=None, case=None, replacement_uid='u1', recheck=False,
                  names=('/cfg/limits', '/scratch/report', '/work/keep', '/tmp/dirty')):
    seed(path)
    rollover = floor(path, replacement_uid)
    ticket = json.loads((FIXTURES / 'workspace-layers.json').read_text(encoding='utf-8')) \
        if case is None else case
    request = dict(ticket, op='auto', id='ws', authority=authority,
                   event_id='build-view', volume='v1', pod_uid='u1')
    if claim is not None:
        request['claim'] = claim
    with closing(connect(path)) as db:
        outcome = run(db, 'workspace', request)
    cold, source, views = cold_reads(path, 'u1', names)
    duplicate = None
    if recheck:
        # Re-running the same build under a new event identity must not add a view.
        with closing(connect(path)) as db:
            duplicate = run(db, 'workspace', dict(request, event_id='build-view-again'))
        cold_again, source, views = cold_reads(path, 'u1', names)
    replay_report = replay(path)
    return {'native': rollover, 'volume_status': source, 'outcome': outcome,
            'cold': cold, 'views': views, 'duplicate': duplicate, 'replay': replay_report}


def audit():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        mosaic = {'/cfg/limits': '7', '/scratch/report': 'ready'}
        result = {
            'operator_stack': scenario(root / 'operator.sqlite', 'operator', ['B', 'A'], {'/cfg/limits': '7'}),
            'auditor_stack': scenario(root / 'auditor.sqlite', 'auditor', ['A', 'B'], {'/scratch/report': 'ready'}),
            'mosaic_with_A_above': scenario(root / 'mosaic-a.sqlite', 'operator', ['B', 'A'], mosaic),
            'mosaic_with_B_above': scenario(root / 'mosaic-b.sqlite', 'operator', ['A', 'B'], mosaic),
            'source_rescheduled': scenario(root / 'replaced.sqlite', 'operator', ['B', 'A'],
                                           {'/cfg/limits': '7'}, 'u1-new'),
            'auto_operator': auto_scenario(root / 'auto-operator.sqlite', 'operator', recheck=True),
            'auto_auditor': auto_scenario(root / 'auto-auditor.sqlite', 'auditor', recheck=True),
            'auto_third': auto_scenario(root / 'auto-third.sqlite', 'desk', case=THIRD_CASE,
                                        claim={'/var/blob/deep': 'l3-deep', '/logs/report': 'ready'},
                                        recheck=True,
                                        names=('/var/blob/deep', '/logs/report', '/app/config',
                                               '/var/blob', '/work/keep')),
            'auto_rescheduled': auto_scenario(root / 'auto-replaced.sqlite', 'operator',
                                              replacement_uid='u1-new'),
        }
    operator = result['operator_stack']
    assert operator['native'] == {'decision': 'pod_bound'}
    assert operator['volume_status'] == 'mounted'
    assert operator['outcome']['decision'] == 'workspace_published'
    assert operator['cold']['/cfg/limits'] == {'decision': 'file_read', 'body': '7', 'layer': 'A'}
    assert operator['cold']['/scratch/report'] == {'decision': 'path_absent'}
    auditor = result['auditor_stack']
    assert auditor['outcome']['decision'] == 'workspace_published'
    assert auditor['cold']['/cfg/limits'] == {'decision': 'path_absent'}
    assert auditor['cold']['/scratch/report'] == {'decision': 'file_read', 'body': 'ready', 'layer': 'B'}
    for accepted in (operator, auditor):
        assert accepted['cold']['/work/keep'] == {'decision': 'file_read', 'body': 'keep', 'layer': 'base'}
        assert accepted['cold']['/tmp/dirty'] == {'decision': 'path_absent'}
        assert accepted['views'] == 1

    auto_operator = result['auto_operator']
    auto_auditor = result['auto_auditor']
    assert auto_operator['outcome']['decision'] == 'workspace_published'
    assert auto_operator['outcome']['order'] == ['B', 'A']
    assert auto_operator['cold']['/cfg/limits'] == {'decision': 'file_read', 'body': '7', 'layer': 'A'}
    assert auto_operator['cold']['/scratch/report'] == {'decision': 'path_absent'}
    assert auto_auditor['outcome']['decision'] == 'workspace_published'
    assert auto_auditor['outcome']['order'] == ['A', 'B']
    assert auto_auditor['cold']['/cfg/limits'] == {'decision': 'path_absent'}
    assert auto_auditor['cold']['/scratch/report'] == {'decision': 'file_read', 'body': 'ready', 'layer': 'B'}
    for accepted in (auto_operator, auto_auditor):
        assert accepted['cold']['/work/keep'] == {'decision': 'file_read', 'body': 'keep', 'layer': 'base'}
        assert accepted['cold']['/tmp/dirty'] == {'decision': 'path_absent'}
        assert accepted['duplicate'] == {'decision': 'workspace_held', 'reason': 'view_exists'}
        assert accepted['views'] == 1

    proof_a = result['mosaic_with_A_above']
    proof_b = result['mosaic_with_B_above']
    assert proof_a['outcome'] == {'decision': 'workspace_held', 'reason': 'predicted_content',
                                  'observed': {'/cfg/limits': '7', '/work/keep': 'keep'}}
    assert proof_b['outcome'] == {'decision': 'workspace_held', 'reason': 'predicted_content',
                                  'observed': {'/scratch/report': 'ready', '/work/keep': 'keep'}}

    third = result['auto_third']
    assert third['outcome']['decision'] == 'workspace_published'
    assert third['outcome']['order'] == ['L1', 'L2', 'L3']
    assert third['cold']['/var/blob/deep'] == {'decision': 'file_read', 'body': 'l3-deep',
                                               'layer': 'L3'}
    assert third['cold']['/logs/report'] == {'decision': 'file_read', 'body': 'ready',
                                              'layer': 'L3'}
    assert third['cold']['/app/config'] == {'decision': 'path_absent'}
    assert third['cold']['/var/blob'] == {'decision': 'path_absent'}
    assert third['cold']['/work/keep'] == {'decision': 'file_read', 'body': 'keep', 'layer': 'base'}
    assert third['duplicate'] == {'decision': 'workspace_held', 'reason': 'view_exists'}
    assert third['views'] == 1

    rescheduled = result['source_rescheduled']
    assert rescheduled['native'] == {'decision': 'pod_bound'}
    assert rescheduled['volume_status'] == 'orphaned'
    assert rescheduled['outcome'] == {'decision': 'workspace_held', 'reason': 'volume_not_current'}
    auto_rescheduled = result['auto_rescheduled']
    assert auto_rescheduled['native'] == {'decision': 'pod_bound'}
    assert auto_rescheduled['volume_status'] == 'orphaned'
    assert auto_rescheduled['outcome'] == {'decision': 'workspace_held', 'reason': 'volume_not_current'}
    assert auto_rescheduled['views'] == 0
    for held in (proof_a, proof_b, rescheduled, auto_rescheduled):
        assert all(row == {'decision': 'workspace_unavailable'} for row in held['cold'].values())
    assert all(item['replay']['verified'] for item in result.values())
    return result


if __name__ == '__main__':
    print(json.dumps(audit(), indent=2, sort_keys=True))
