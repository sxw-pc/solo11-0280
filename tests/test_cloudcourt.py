import json,tempfile,unittest
from pathlib import Path
import cloudcourt
from cloudcourt.store import connect,run,replay,one
from cloudcourt.pressure import free_bytes

ROOT=Path(__file__).resolve().parents[1]
EVENTS=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))

class CloudCourtTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite';self.db=connect(str(self.path))
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def feed(self,stop=None):
        return [run(self.db,e['command'],e['input']) for e in EVENTS[:stop]]
    def test_cross_system_pressure_reclaim_and_eviction(self):
        result=self.feed()
        self.assertEqual(result[13],{'decision':'pressure','free':5})
        self.assertEqual(result[14],{'decision':'reclaim_pending','free':5})
        self.assertEqual(result[17],{'decision':'pressure','free':10})
        self.assertEqual(result[19]['targets'],['v2'])
        self.assertEqual(result[20],{'decision':'eviction_executed','owner':'tenant','remaining':0,'free':25})
        self.assertEqual(result[21],{'decision':'resolved','free':25})
        self.assertEqual(one(self.db,"SELECT status FROM ephemeral_volumes WHERE id='v2'")['status'],'evicted')
        self.assertEqual(one(self.db,"SELECT owner FROM loss_cases WHERE id='loss'")['owner'],'tenant')
    def test_volume_quota_prevents_parallel_overcommit(self):
        self.feed(5)
        result=run(self.db,'volume',{'event_id':'extra','op':'mount','id':'extra','pod':'p1','pod_uid':'u1','tenant':'t1','bytes_limit':15})
        self.assertEqual(result['decision'],'quota_exceeded')
        self.assertEqual(one(self.db,"SELECT COUNT(*) n FROM ephemeral_volumes WHERE tenant='t1'")['n'],1)
    def test_pod_rebuild_does_not_transfer_old_usage(self):
        self.feed(10)
        self.assertEqual(run(self.db,'volume',{'event_id':'p1-rebuild','op':'pod','id':'p1','uid':'u1-new','tenant':'t3','node':'n','generation':2})['decision'],'pod_bound')
        self.assertEqual(one(self.db,"SELECT status FROM ephemeral_volumes WHERE id='v1'")['status'],'orphaned')
        self.assertEqual(run(self.db,'volume',{'event_id':'old-usage','op':'sample','id':'old-usage','volume':'v1','pod_uid':'u1','source':'agent','at':6,'bytes':20})['decision'],'sample_denied')
        run(self.db,'pressure',EVENTS[10]['input'])
        self.assertEqual(free_bytes(self.db,'n'),5)
    def test_source_conflict_blocks_pressure_and_eviction(self):
        self.feed(10)
        result=run(self.db,'volume',{'event_id':'third-source','op':'sample','id':'third-source','volume':'v1','pod_uid':'u1','source':'other','at':5,'bytes':18})
        self.assertEqual(result['decision'],'usage_conflict')
        run(self.db,'pressure',EVENTS[10]['input'])
        self.assertEqual(run(self.db,'pressure',{'event_id':'uncertain-window','op':'pressure-evaluate','id':'uncertain-window','node':'n','start':10,'ends':20})['decision'],'usage_uncertain')
        self.assertEqual(run(self.db,'volume',{'event_id':'new-single','op':'sample','id':'new-single','volume':'v1','pod_uid':'u1','source':'agent','at':6,'bytes':20})['decision'],'usage_waiting')
        self.assertEqual(run(self.db,'pressure',{'event_id':'still-uncertain','op':'pressure-evaluate','id':'still-uncertain','node':'n','start':10,'ends':20})['decision'],'usage_uncertain')
    def test_single_low_sample_is_transient(self):
        self.feed(12)
        self.assertEqual(run(self.db,'pressure',{'event_id':'early-window','op':'pressure-evaluate','id':'early-window','node':'n','start':10,'ends':15})['decision'],'transient')
        self.assertEqual(run(self.db,'eviction',{'event_id':'premature-plan','op':'eviction-plan','id':'premature-plan','node':'n','window':'early-window','at':16})['decision'],'plan_denied')
    def test_disputed_disk_evidence_interrupts_pressure_window(self):
        self.feed(12)
        self.assertEqual(run(self.db,'pressure',{'event_id':'bad-disk-middle','op':'disk-sample','id':'bad-disk-middle','node':'n','disk_uid':'disk-1','generation':1,'at':15,'free':999})['decision'],'sample_disputed')
        self.assertEqual(run(self.db,'pressure',EVENTS[12]['input'])['decision'],'sample_trusted')
        self.assertEqual(run(self.db,'pressure',{'event_id':'bad-window','op':'pressure-evaluate','id':'bad-window','node':'n','start':10,'ends':20})['decision'],'review')
    def test_reclaim_waits_for_matching_disk_evidence(self):
        self.feed(15)
        self.assertEqual(one(self.db,"SELECT status FROM reclaim_receipts WHERE id='reclaim'")['status'],'pending')
        self.assertEqual(free_bytes(self.db,'n'),5)
        self.assertEqual(run(self.db,'pressure',{'event_id':'wrong-free','op':'disk-sample','id':'wrong-free','node':'n','disk_uid':'disk-1','generation':1,'at':29,'free':11})['decision'],'sample_disputed')
        self.assertEqual(one(self.db,"SELECT status FROM reclaim_receipts WHERE id='reclaim'")['status'],'pending')
        self.assertEqual(run(self.db,'pressure',EVENTS[15]['input'])['decision'],'sample_trusted')
        self.assertEqual(free_bytes(self.db,'n'),10)
    def test_planned_eviction_does_not_release_quota_or_create_loss(self):
        self.feed(20)
        self.assertEqual(one(self.db,"SELECT status FROM ephemeral_volumes WHERE id='v2'")['status'],'mounted')
        self.assertEqual(one(self.db,'SELECT COUNT(*) n FROM loss_cases')['n'],0)
        self.assertEqual(one(self.db,"SELECT protected FROM eviction_targets WHERE plan='plan' AND volume='v2'")['protected'],0)
        self.assertIsNone(one(self.db,"SELECT * FROM eviction_targets WHERE plan='plan' AND volume='v1'"))
    def test_old_disk_and_old_uid_cannot_produce_execution(self):
        result=self.feed()
        self.assertEqual([r['decision'] for r in result[-3:]],['sample_denied','sample_denied','execution_denied'])
        self.assertEqual(one(self.db,'SELECT COUNT(*) n FROM loss_cases')['n'],1)
    def test_disk_replacement_invalidates_pending_eviction(self):
        self.feed(20)
        self.assertEqual(run(self.db,'pressure',{'event_id':'replace-disk','op':'disk','node':'n','disk_uid':'disk-2','generation':2,'capacity':100,'base_used':60,'threshold':20,'min_duration':10})['decision'],'disk_recorded')
        self.assertEqual(run(self.db,'eviction',{'event_id':'unsafe-execute','op':'eviction-execute','id':'unsafe-loss','plan':'plan','volume':'v2','receipt':'stale','at':42})['decision'],'pressure_stale')
        self.assertEqual(one(self.db,'SELECT COUNT(*) n FROM loss_cases')['n'],0)
    def test_reclaim_after_plan_can_cancel_eviction_necessity(self):
        self.feed(20)
        self.assertEqual(run(self.db,'pressure',{'event_id':'more-reclaim','op':'reclaim','id':'more-reclaim','node':'n','volume':'v1','bytes':10,'at':42,'receipt':'cleaner-ack-2'})['decision'],'reclaim_pending')
        self.assertEqual(run(self.db,'pressure',{'event_id':'more-disk','op':'disk-sample','id':'more-disk','node':'n','disk_uid':'disk-1','generation':1,'at':43,'free':20})['decision'],'sample_trusted')
        self.assertEqual(run(self.db,'eviction',{'event_id':'no-longer-needed','op':'eviction-execute','id':'no-longer-needed','plan':'plan','volume':'v2','receipt':'late','at':44})['decision'],'pressure_stale')
        self.assertEqual(one(self.db,'SELECT COUNT(*) n FROM loss_cases')['n'],0)
    def test_new_disk_sample_requires_new_pressure_window(self):
        self.feed(20)
        self.assertEqual(run(self.db,'pressure',{'event_id':'new-disk-sample','op':'disk-sample','id':'new-disk-sample','node':'n','disk_uid':'disk-1','generation':1,'at':43,'free':999})['decision'],'sample_disputed')
        self.assertEqual(run(self.db,'eviction',{'event_id':'after-dispute','op':'eviction-execute','id':'after-dispute','plan':'plan','volume':'v2','receipt':'late','at':44})['decision'],'pressure_stale')
    def test_six_fixtures_and_event_replay(self):
        for command in ('volume','pressure','eviction'):
            for kind in ('normal','failure'):
                with self.subTest(command=command,kind=kind):
                    db=connect(':memory:')
                    commands=json.loads((ROOT/'fixtures'/f'{command}-{kind}.json').read_text(encoding='utf-8'))
                    results=[run(db,e['command'],e['input']) for e in commands]
                    self.assertTrue(results)
                    db.close()
        self.feed()
        report=replay(str(self.path))
        self.assertTrue(report['verified'],report['divergences'])
        self.assertEqual(report['decisions'],25)
    def test_event_identity_and_module_origin(self):
        self.feed(1)
        self.assertEqual(run(self.db,'volume',EVENTS[0]['input'])['decision'],'quota_bound')
        self.assertEqual(run(self.db,'volume',dict(EVENTS[0]['input'],bytes_limit=999))['decision'],'event_identity_conflict')
        self.assertEqual(Path(cloudcourt.__file__).resolve().parents[1],ROOT)

print('module_file',cloudcourt.__file__)
