"""Drive the disk model and read real service guarantee receipts from the ledger."""

from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cloudcourt.store import connect, run, replay

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / f"io-{name}.json").read_bytes())


def play(db, name):
    return [run(db, event["command"], event["input"]) for event in fixture(name)][-2:]


class DiskGuaranteeTest(unittest.TestCase):
    def test_same_requests_publish_distinct_real_probe_sources(self):
        for name, value, source, ticks in [("old", 5, "boot", [3, 13]), ("new", 51, "wb1", [5, 13])]:
            with self.subTest(name=name), TemporaryDirectory() as temp:
                path = str(Path(temp) / "board.sqlite")
                with closing(connect(path)) as db:
                    result, filed = play(db, name)
                self.assertEqual(result["verdict"]["decision"], "guarantee_met")
                self.assertEqual(filed["result"], result)
                self.assertEqual(filed["guarantee"], "g")
                self.assertEqual([row["tick"] for row in result["actual"]["flushes"]], ticks)
                probe = filed["result"]["verdict"]["reads"]["qb"]
                self.assertEqual((probe["value"], probe["source"]), (value, source))
                self.assertTrue(replay(path)["verified"])

    def test_slower_physical_flush_misses_actual_deadline_on_the_same_tape(self):
        with TemporaryDirectory() as temp:
            path = str(Path(temp) / "board.sqlite")
            with closing(connect(path)) as db:
                result, filed = play(db, "slow")
            self.assertTrue(replay(path)["verified"])
        self.assertEqual(result["verdict"], {"decision": "held", "reason": "late_durable", "request": "wa2", "tick": 14})
        self.assertEqual(result["actual"]["durable"]["wb1"], 14)
        self.assertEqual(filed, {"decision": "receipt_unavailable"})

    def test_expired_cover_cannot_file_a_physically_valid_tape(self):
        with closing(connect(":memory:")) as db:
            *setup, launch, read = fixture("old")
            for ev in setup:
                run(db, ev["command"], ev["input"])
            launch["input"]["start"] = 27
            failed = run(db, "io", launch["input"])
            self.assertEqual(failed, {"decision": "guarantee_unavailable"})
            self.assertEqual(run(db, "io", read["input"]), {"decision": "receipt_unavailable"})

    def test_filed_ticket_and_old_receipt_survive_a_second_attempt(self):
        with TemporaryDirectory() as temp:
            path = str(Path(temp) / "board.sqlite")
            with closing(connect(path)) as db:
                _, filed = play(db, "old")
                new = fixture("new")[-2]["input"]
                new["event_id"] = "attempt-on-filed-ticket"
                new["ticket"] = fixture("old")[-2]["input"]["ticket"]
                self.assertEqual(run(db, "io", new), {"decision": "ticket_already_filed"})
            with closing(connect(path)) as db:
                read = fixture("old")[-1]["input"]
                read["event_id"] = "cold-receipt-read"
                self.assertEqual(run(db, "io", read), filed)
            self.assertTrue(replay(path)["verified"])
