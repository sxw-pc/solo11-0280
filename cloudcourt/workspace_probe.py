"""Cold-check the bytes of two different legal workspace compositions."""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from .store import connect, replay, run

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


def scenario(path, authority, order, claim, replacement_uid='u1'):
    with closing(connect(path)) as db:
        for step in json.loads((FIXTURES / 'volume-normal.json').read_text(encoding='utf-8')):
            run(db, step['command'], step['input'])
        rollover = run(db, 'volume', dict(op='pod', id='p1', uid=replacement_uid, node='n',
                                          tenant='t1', generation=2, event_id='rollover'))
        case = json.loads((FIXTURES / 'workspace-layers.json').read_text(encoding='utf-8'))
        outcome = run(db, 'workspace', dict(case, op='manual', id='ws', authority=authority,
                                            event_id='build-view', volume='v1', pod_uid='u1',
                                            order=order, claim=claim))
    with closing(connect(path)) as db:
        cold = {name: run(db, 'workspace', dict(op='read', id='ws', pod_uid='u1', path=name,
                                                event_id=f'cold-{number}'))
                for number, name in enumerate(('/cfg/limits', '/scratch/report', '/work/keep', '/tmp/dirty'))}
        source = db.execute('SELECT status FROM ephemeral_volumes WHERE id=?', ('v1',)).fetchone()['status']
    return {'native': rollover, 'volume_status': source, 'outcome': outcome,
            'cold': cold, 'replay': replay(path)}


def audit():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        mosaic = {'/cfg/limits': '7', '/scratch/report': 'ready'}
        result = {
            'operator_stack': scenario(root / 'operator.sqlite', 'operator', ['B', 'A'], {'/cfg/limits': '7'}),
            'auditor_stack': scenario(root / 'auditor.sqlite', 'auditor', ['A', 'B'], {'/scratch/report': 'ready'}),
            'mosaic_with_A_above': scenario(root / 'mosaic-a.sqlite', 'operator', ['B', 'A'], mosaic),
            'mosaic_with_B_above': scenario(root / 'mosaic-b.sqlite', 'operator', ['A', 'B'], mosaic),
            'source_rescheduled': scenario(root / 'replaced.sqlite', 'operator', ['B', 'A'], {'/cfg/limits': '7'}, 'u1-new'),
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
    proof_a = result['mosaic_with_A_above']
    proof_b = result['mosaic_with_B_above']
    assert proof_a['outcome'] == {'decision': 'workspace_held', 'reason': 'predicted_content',
                                  'observed': {'/cfg/limits': '7', '/work/keep': 'keep'}}
    assert proof_b['outcome'] == {'decision': 'workspace_held', 'reason': 'predicted_content',
                                  'observed': {'/scratch/report': 'ready', '/work/keep': 'keep'}}
    rescheduled = result['source_rescheduled']
    assert rescheduled['native'] == {'decision': 'pod_bound'}
    assert rescheduled['volume_status'] == 'orphaned'
    assert rescheduled['outcome'] == {'decision': 'workspace_held', 'reason': 'volume_not_current'}
    for held in (proof_a, proof_b, rescheduled):
        assert all(row == {'decision': 'workspace_unavailable'} for row in held['cold'].values())
    assert all(item['replay']['verified'] for item in result.values())
    return result


if __name__ == '__main__':
    print(json.dumps(audit(), indent=2, sort_keys=True))
