import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from cloudcourt.store import connect, one, run
from cloudcourt.workspace_probe import FIXTURES, THIRD_CASE, audit, auto_scenario, seed, floor


class WorkspaceLayerTest(unittest.TestCase):
    def test_actual_views_and_invalid_mosaic(self):
        observed = audit()
        self.assertEqual(observed['operator_stack']['outcome']['decision'], 'workspace_published')
        self.assertEqual(observed['auditor_stack']['outcome']['decision'], 'workspace_published')

    def test_auto_publishes_each_authority_view_without_a_given_order(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            operator = auto_scenario(root / 'operator.sqlite', 'operator', recheck=True)
            auditor = auto_scenario(root / 'auditor.sqlite', 'auditor', recheck=True)
        self.assertEqual(operator['outcome']['decision'], 'workspace_published')
        self.assertEqual(operator['outcome']['order'], ['B', 'A'])
        self.assertEqual(operator['cold']['/cfg/limits'],
                         {'decision': 'file_read', 'body': '7', 'layer': 'A'})
        self.assertEqual(operator['cold']['/scratch/report'], {'decision': 'path_absent'})
        self.assertEqual(auditor['outcome']['decision'], 'workspace_published')
        self.assertEqual(auditor['outcome']['order'], ['A', 'B'])
        self.assertEqual(auditor['cold']['/cfg/limits'], {'decision': 'path_absent'})
        self.assertEqual(auditor['cold']['/scratch/report'],
                         {'decision': 'file_read', 'body': 'ready', 'layer': 'B'})
        for accepted in (operator, auditor):
            self.assertEqual(accepted['cold']['/work/keep'],
                             {'decision': 'file_read', 'body': 'keep', 'layer': 'base'})
            self.assertEqual(accepted['cold']['/tmp/dirty'], {'decision': 'path_absent'})
            self.assertEqual(accepted['duplicate'],
                             {'decision': 'workspace_held', 'reason': 'view_exists'})
            self.assertEqual(accepted['views'], 1)
            self.assertTrue(accepted['replay']['verified'])

    def test_mosaic_claim_cannot_be_spliced_across_orders(self):
        observed = audit()
        for name in ('mosaic_with_A_above', 'mosaic_with_B_above'):
            held = observed[name]
            self.assertEqual(held['outcome']['decision'], 'workspace_held')
            self.assertEqual(held['outcome']['reason'], 'predicted_content')
            self.assertEqual(held['views'], 0)
            for row in held['cold'].values():
                self.assertEqual(row, {'decision': 'workspace_unavailable'})

    def test_three_layer_file_directory_swap_and_rebuild(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'third.sqlite'
            observed = auto_scenario(
                path, 'desk', case=THIRD_CASE,
                claim={'/var/blob/deep': 'l3-deep', '/logs/report': 'ready'}, recheck=True,
                names=('/var/blob/deep', '/logs/report', '/app/config', '/var/blob', '/work/keep'))
        self.assertEqual(observed['outcome']['decision'], 'workspace_published')
        self.assertEqual(observed['outcome']['order'], ['L1', 'L2', 'L3'])
        self.assertEqual(observed['cold']['/var/blob/deep'],
                         {'decision': 'file_read', 'body': 'l3-deep', 'layer': 'L3'})
        self.assertEqual(observed['cold']['/logs/report'],
                         {'decision': 'file_read', 'body': 'ready', 'layer': 'L3'})
        self.assertEqual(observed['cold']['/app/config'], {'decision': 'path_absent'})
        self.assertEqual(observed['cold']['/var/blob'], {'decision': 'path_absent'})
        self.assertEqual(observed['cold']['/work/keep'],
                         {'decision': 'file_read', 'body': 'keep', 'layer': 'base'})
        self.assertEqual(observed['duplicate'], {'decision': 'workspace_held', 'reason': 'view_exists'})
        self.assertEqual(observed['views'], 1)
        self.assertTrue(observed['replay']['verified'])

    def test_uid_rebuild_orphans_volume_and_blocks_new_view(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'replaced.sqlite'
            seed(path)
            self.assertEqual(floor(path, 'u1-new'), {'decision': 'pod_bound'})
            with closing(connect(path)) as db:
                status = one(db, "SELECT status FROM ephemeral_volumes WHERE id='v1'")['status']
                case = json.loads((FIXTURES / 'workspace-layers.json').read_text(encoding='utf-8'))
                outcome = run(db, 'workspace', dict(case, op='auto', id='ws', authority='operator',
                                                    event_id='build', volume='v1', pod_uid='u1'))
                reads = [run(db, 'workspace', dict(op='read', id='ws', pod_uid='u1', path=name,
                                                  event_id=f'read-{i}'))
                         for i, name in enumerate(('/cfg/limits', '/work/keep'))]
                self.assertEqual(one(db, 'SELECT COUNT(*) n FROM workspace_views')['n'], 0)
        self.assertEqual(status, 'orphaned')
        self.assertEqual(outcome, {'decision': 'workspace_held', 'reason': 'volume_not_current'})
        for row in reads:
            self.assertEqual(row, {'decision': 'workspace_unavailable'})

    def test_replay_and_repeat_do_not_add_a_view(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'repeat.sqlite'
            published = auto_scenario(path, 'operator', recheck=True)
            with closing(connect(path)) as db:
                views = one(db, 'SELECT COUNT(*) n FROM workspace_views')['n']
        self.assertEqual(published['views'], 1)
        self.assertEqual(published['duplicate'], {'decision': 'workspace_held', 'reason': 'view_exists'})
        self.assertTrue(published['replay']['verified'], published['replay']['divergences'])
        self.assertEqual(views, 1)


if __name__ == '__main__':
    unittest.main()
