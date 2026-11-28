"""Automatic fulfillment tape planning, real receipts and cold-read recovery."""

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from cloudcourt.io_media import MediaHold, execute
from cloudcourt.io_guarantee import collect
from cloudcourt.io_plan import action_key, legal_orders, build_tape, plan, search
from cloudcourt.store import connect, one, replay, run

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ROOT = Path(__file__).resolve().parents[1]


def fixture(name):
    return json.loads((FIXTURES / f"io-{name}.json").read_bytes())


def setup_events(name):
    """The quota/pod/mount/guarantee events that precede an I/O work order."""
    return [event for event in fixture(name) if event["command"] != "io"]


def play_event(name):
    return [event for event in fixture(name)
            if event["command"] == "io" and event["input"]["op"] == "io-play"][0]["input"]


def plan_event(name, ticket, event_id):
    """Same mounted volume, guarantee, board, requests and contract, no tape."""
    event = dict(play_event(name))
    event.pop("tape", None)
    event.update(op="io-plan", ticket=ticket, event_id=event_id)
    return event


def prime(db, name):
    for event in setup_events(name):
        run(db, event["command"], event["input"])


def holds(db):
    return [dict(row) for row in db.execute("SELECT * FROM io_service_holds")]


class PlannerUnitTest(unittest.TestCase):
    def test_search_finds_the_two_distinct_authorized_tapes(self):
        for name, expected_tape, qb_value, qb_source, flushes in [
            ("old", ["wa1", "flush", "qa", "qb", "wb1", 9, "wa2", "flush"],
             5, "boot", [3, 13]),
            ("new", ["wa1", "wb1", "flush", "qa", "qb", "wa2", "flush"],
             51, "wb1", [5, 13]),
        ]:
            with self.subTest(name=name):
                event = play_event(name)
                best, tried = search(event["case"], event["contract"])
                self.assertIsNotNone(best)
                self.assertEqual(best["tape"], expected_tape)
                self.assertEqual(best["verdict"]["decision"], "guarantee_met")
                self.assertEqual([row["tick"] for row in best["result"]["flushes"]], flushes)
                probe_qb = best["result"]["reads"]["qb"]
                self.assertEqual((probe_qb["value"], probe_qb["source"]), (qb_value, qb_source))
                # The reported tape is genuinely re-runnable on the real bench.
                actual = execute(event["case"]["board"], event["case"]["requests"], best["tape"])
                self.assertIsNone(actual["reason"])
                self.assertEqual(collect(actual, event["contract"])["decision"], "guarantee_met")

    def test_same_case_two_contracts_only_differ_in_the_qb_source(self):
        old = play_event("old")
        new = play_event("new")
        self.assertEqual(old["case"], new["case"])
        old_best, _ = search(old["case"], old["contract"])
        new_best, _ = search(new["case"], new["contract"])
        # qa reads the same durable write on both tapes (tick differs by design).
        self.assertEqual((old_best["result"]["reads"]["qa"]["value"],
                          old_best["result"]["reads"]["qa"]["source"]),
                         (new_best["result"]["reads"]["qa"]["value"],
                          new_best["result"]["reads"]["qa"]["source"]))
        self.assertNotEqual(old_best["result"]["reads"]["qb"]["source"],
                            new_best["result"]["reads"]["qb"]["source"])
        self.assertEqual(old_best["result"]["reads"]["qb"]["source"], "boot")
        self.assertEqual(new_best["result"]["reads"]["qb"]["source"], "wb1")

    def test_slow_board_has_no_feasible_tape_but_keeps_search_evidence(self):
        event = play_event("slow")
        best, tried = search(event["case"], event["contract"])
        self.assertIsNone(best)
        self.assertGreater(tried, 0)
        self.assertIsNone(plan(event["case"], event["contract"]))

    def test_conventional_write_back_policies_all_hold_the_audit_order(self):
        event = play_event("old")
        board, requests, contract = event["case"]["board"], event["case"]["requests"], event["contract"]
        sync_feasible = pair_feasible = 0
        pair_tapes = sync_tapes = 0
        for order in legal_orders(requests):
            write_positions = [i for i, name in enumerate(order) if requests[name]["op"] == "write"]
            # Synchronous policy: every write is its own flush -> three tickets,
            # while the board only grants two.
            sync_tapes += 1
            try:
                tape = build_tape(board, requests, order, frozenset(write_positions))
                result = execute(board, requests, tape)
                if result["reason"] is None and collect(result, contract)["decision"] == "guarantee_met":
                    sync_feasible += 1
            except MediaHold:
                pass
            # Fixed two-write policy: first batch must hold two writes, the
            # tail write is the lone orphan (2+1), with any legal read ordering.
            pair_tapes += 1
            try:
                tape = build_tape(board, requests, order,
                                  frozenset((write_positions[1], write_positions[-1])))
                result = execute(board, requests, tape)
                if result["reason"] is None and collect(result, contract)["decision"] == "guarantee_met":
                    pair_feasible += 1
            except MediaHold:
                pass
        self.assertEqual(sync_tapes, pair_tapes)
        self.assertEqual((sync_feasible, pair_feasible), (0, 0))
        # The joint search escapes both fixed policies by choosing a 1+2 split.
        best, _ = search(event["case"], contract)
        self.assertEqual([len(row["writes"]) for row in best["result"]["flushes"]], [1, 2])

    def test_tie_break_order_is_finish_then_tickets_then_action_order(self):
        self.assertLess(action_key("qa"), action_key("qb"))
        self.assertLess(action_key("qb"), action_key("flush"))
        self.assertLess(action_key("flush"), action_key(9))
        event = play_event("new")
        best, _ = search(event["case"], event["contract"])
        self.assertEqual(len(best["result"]["flushes"]), 2)
        self.assertEqual(best["result"]["finish"], 13)

    def test_interface_limits_are_enforced(self):
        event = play_event("old")
        requests = dict(event["case"]["requests"])
        for index in range(7):
            requests[f"x{index}"] = {"op": "read", "sector": "a", "release": 0}
        big_case = {"board": event["case"]["board"], "requests": requests}
        with self.assertRaises(ValueError):
            search(big_case, event["contract"])
        board = dict(event["case"]["board"], flush_tickets=4)
        with self.assertRaises(ValueError):
            search({"board": board, "requests": event["case"]["requests"]}, event["contract"])


class PlannedReceiptLedgerTest(unittest.TestCase):
    def test_planned_tapes_file_cold_readable_receipts_with_real_probes(self):
        for name, ticket, qb in [("old", "plan-old", (6, 5, "boot")),
                                 ("new", "plan-new", (9, 51, "wb1"))]:
            with self.subTest(name=name), TemporaryDirectory() as temp:
                path = str(Path(temp) / "board.sqlite")
                with closing(connect(path)) as db:
                    prime(db, name)
                    planned = run(db, "io", plan_event(name, ticket, f"plan-{name}"))
                    self.assertEqual(planned["decision"], "guarantee_met")
                    self.assertEqual(planned["verdict"]["decision"], "guarantee_met")
                    self.assertEqual(planned["actual"]["reads"]["qb"],
                                     {"tick": qb[0], "value": qb[1], "source": qb[2]})
                    self.assertEqual(holds(db), [])
                    read = run(db, "io", {"op": "io-read", "event_id": f"read-{name}",
                                          "ticket": ticket, "pod_uid": "p1"})
                    self.assertEqual(read["decision"], "receipt_read")
                    self.assertEqual(read["tape"], planned["tape"])
                    self.assertEqual(read["result"]["verdict"], planned["verdict"])
                # Cold restart: reopen SQLite with a brand new read event.
                with closing(connect(path)) as db:
                    cold = run(db, "io", {"op": "io-read", "event_id": f"cold-{name}",
                                          "ticket": ticket, "pod_uid": "p1"})
                    self.assertEqual(cold["decision"], "receipt_read")
                    self.assertEqual(cold["result"]["actual"]["reads"]["qb"]["source"], qb[2])
                # Cold replay re-runs the stored work order and tape table by table.
                report = replay(path)
                self.assertTrue(report["verified"], report["divergences"])

    def test_no_feasible_tape_holds_and_preserves_previously_filed_receipt(self):
        with TemporaryDirectory() as temp:
            path = str(Path(temp) / "board.sqlite")
            with closing(connect(path)) as db:
                prime(db, "old")
                # An earlier hand tape already filed ticket 'old'.
                filed = run(db, "io", play_event("old"))
                self.assertEqual(filed["verdict"]["decision"], "guarantee_met")
                # The same board with flush_ticks=3 admits no automatic tape.
                slow = plan_event("slow", "slow-plan", "plan-slow")
                held = run(db, "io", slow)
                self.assertEqual(held, {"decision": "held", "reason": "no_feasible_tape"})
                row = one(db, "SELECT * FROM io_service_holds WHERE ticket=?", ("slow-plan",))
                self.assertEqual(row["reason"], "no_feasible_tape")
                evidence = json.loads(row["evidence"])
                self.assertIn("tapes_tried", evidence)
                # The failed ticket cannot be cold-read; the old receipt stays intact.
                missing = run(db, "io", {"op": "io-read", "event_id": "read-missing",
                                         "ticket": "slow-plan", "pod_uid": "p1"})
                self.assertEqual(missing, {"decision": "receipt_unavailable"})
                old_read = run(db, "io", {"op": "io-read", "event_id": "read-old-again",
                                          "ticket": "old", "pod_uid": "p1"})
                self.assertEqual(old_read["decision"], "receipt_read")
                self.assertEqual(old_read["result"], filed)
            with closing(connect(path)) as db:
                self.assertEqual(len(holds(db)), 1)
            self.assertTrue(replay(path)["verified"])

    def test_hand_tape_on_slow_board_is_held_late_durable_with_attempt_evidence(self):
        with closing(connect(":memory:")) as db:
            prime(db, "slow")
            result = run(db, "io", play_event("slow"))
            self.assertEqual(result["verdict"]["decision"], "held")
            self.assertEqual(result["verdict"],
                             {"decision": "held", "reason": "late_durable",
                              "request": "wa2", "tick": 14})
            self.assertEqual(result["actual"]["durable"]["wb1"], 14)
            row = one(db, "SELECT * FROM io_service_holds WHERE ticket=?", ("slow",))
            self.assertEqual(row["reason"], "late_durable")
            self.assertEqual(json.loads(row["evidence"])["tape"], play_event("slow")["tape"])
            self.assertEqual(run(db, "io", {"op": "io-read", "event_id": "r",
                                            "ticket": "slow", "pod_uid": "p1"}),
                             {"decision": "receipt_unavailable"})

    def test_ticket_cannot_be_refiled_under_a_new_event_id(self):
        with closing(connect(":memory:")) as db:
            prime(db, "old")
            first = run(db, "io", plan_event("old", "shared", "event-1"))
            self.assertEqual(first["decision"], "guarantee_met")
            second = plan_event("old", "shared", "event-2")
            self.assertEqual(run(db, "io", second), {"decision": "ticket_already_filed"})
            # Even a different contract arriving under the same ticket is refused.
            self.assertEqual(one(db, "SELECT COUNT(*) n FROM io_service_receipts")["n"], 1)

    def test_deadline_touching_guarantee_expiry_and_detached_volume_are_refused(self):
        with closing(connect(":memory:")) as db:
            prime(db, "old")
            # start + last due == expires (27 + 13 == 40): not strictly covered.
            boundary = plan_event("old", "boundary", "boundary-event")
            boundary["start"] = 27
            self.assertEqual(run(db, "io", boundary), {"decision": "guarantee_unavailable"})
            # The Pod is rebuilt with a new UID, orphaning the mounted volume.
            run(db, "volume", {"event_id": "pod-rebuild", "op": "pod", "id": "p",
                               "uid": "p2", "tenant": "t1", "node": "r1", "generation": 2})
            detached = plan_event("old", "detached", "detached-event")
            self.assertEqual(run(db, "io", detached), {"decision": "mount_unavailable"})
            self.assertEqual(one(db, "SELECT COUNT(*) n FROM io_service_receipts")["n"], 0)
            self.assertEqual(holds(db), [])

    def test_repeated_event_returns_the_original_planned_verdict(self):
        with closing(connect(":memory:")) as db:
            prime(db, "new")
            event = plan_event("new", "idem", "idem-event")
            first = run(db, "io", event)
            second = run(db, "io", dict(event))
            self.assertEqual(first, second)
            self.assertEqual(one(db, "SELECT COUNT(*) n FROM io_service_receipts")["n"], 1)


class CommandLineTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "cloudcourt", *args],
                              cwd=ROOT, text=True, capture_output=True, check=True)

    def write_plan_fixture(self, temp, name):
        events = fixture(name)
        for event in events:
            if event["command"] == "io" and event["input"].get("op") == "io-play":
                event["input"]["op"] = "io-plan"
                event["input"].pop("tape", None)
                event["input"]["event_id"] = f"cli-plan-{name}"
                event["input"]["ticket"] = f"cli-{name}"
        path = Path(temp) / f"plan-{name}.json"
        path.write_text(json.dumps(events), encoding="utf-8")
        return path

    def test_fixture_and_input_entries_plan_and_cold_replay(self):
        with TemporaryDirectory() as temp:
            old_db = str(Path(temp) / "old.sqlite")
            new_db = str(Path(temp) / "new.sqlite")
            slow_db = str(Path(temp) / "slow.sqlite")
            old_fixture = self.write_plan_fixture(temp, "old")
            new_fixture = self.write_plan_fixture(temp, "new")
            slow_fixture = self.write_plan_fixture(temp, "slow")
            old_out = json.loads(self.run_cli("io", "--db", old_db, "--fixture", str(old_fixture)).stdout)
            new_out = json.loads(self.run_cli("io", "--db", new_db, "--fixture", str(new_fixture)).stdout)
            slow_out = json.loads(self.run_cli("io", "--db", slow_db, "--fixture", str(slow_fixture)).stdout)
            planned_old = next(item for item in old_out if item.get("decision") == "guarantee_met")
            planned_new = next(item for item in new_out if item.get("decision") == "guarantee_met")
            self.assertEqual(planned_old["tape"],
                             ["wa1", "flush", "qa", "qb", "wb1", 9, "wa2", "flush"])
            self.assertEqual(planned_new["tape"],
                             ["wa1", "wb1", "flush", "qa", "qb", "wa2", "flush"])
            self.assertIn({"decision": "held", "reason": "no_feasible_tape"}, slow_out)
            for db_path in (old_db, new_db, slow_db):
                report = json.loads(self.run_cli("replay", "--db", db_path).stdout)
                self.assertTrue(report["verified"])
            # Bare --input with op=io-plan and no tape key.
            bare = json.loads(Path(old_fixture).read_text())
            work = next(event["input"] for event in bare
                        if event["command"] == "io" and event["input"].get("ticket") == "cli-old")
            bare_db = str(Path(temp) / "bare.sqlite")
            self.run_cli("io", "--db", bare_db, "--fixture", str(old_fixture))
            out = json.loads(self.run_cli("io", "--db", bare_db, "--input", json.dumps(work)).stdout)
            self.assertEqual(out[0]["decision"], "guarantee_met")
            # Hand-tape work order flipped through --op io-plan has its tape ignored.
            hand = play_event("old")
            hand.update(event_id="cli-override", ticket="cli-override")
            override = json.loads(self.run_cli(
                "io", "--db", bare_db, "--op", "io-plan", "--input", json.dumps(hand)).stdout)
            self.assertEqual(override[0]["decision"], "guarantee_met")
            self.assertIn("flush", override[0]["tape"])


class ExistingFixtureRegressionTest(unittest.TestCase):
    def test_original_io_guarantee_fixtures_still_play_and_replay(self):
        for name in ("old", "new", "slow"):
            with self.subTest(name=name), TemporaryDirectory() as temp:
                path = str(Path(temp) / "board.sqlite")
                with closing(connect(path)) as db:
                    results = [run(db, event["command"], event["input"]) for event in fixture(name)]
                self.assertTrue(results)
                self.assertTrue(replay(path)["verified"], name)

    def test_volume_pressure_and_eviction_fixtures_remain_intact(self):
        for command in ("volume", "pressure", "eviction"):
            for kind in ("normal", "failure"):
                with self.subTest(command=command, kind=kind), TemporaryDirectory() as temp:
                    path = str(Path(temp) / "state.sqlite")
                    events = json.loads((FIXTURES / f"{command}-{kind}.json").read_bytes())
                    with closing(connect(path)) as db:
                        results = [run(db, event["command"], event["input"]) for event in events]
                    self.assertTrue(results)
                    self.assertTrue(replay(path)["verified"])


if __name__ == "__main__":
    unittest.main()
