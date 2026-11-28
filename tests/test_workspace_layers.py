import unittest
from cloudcourt.workspace_probe import audit


class WorkspaceLayerTest(unittest.TestCase):
    def test_actual_views_and_invalid_mosaic(self):
        observed = audit()
        self.assertEqual(observed['operator_stack']['outcome']['decision'], 'workspace_published')
        self.assertEqual(observed['auditor_stack']['outcome']['decision'], 'workspace_published')


if __name__ == '__main__':
    unittest.main()
