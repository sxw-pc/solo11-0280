"""Replay supplied or planned service tapes against mounted volumes and file
real, cold-readable fulfillment receipts."""

import json

from .eviction import guarantee
from .io_guarantee import collect
from .io_media import execute
from .io_plan import search
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS io_service_receipts (
    ticket TEXT PRIMARY KEY, guarantee_id TEXT, volume TEXT, pod_uid TEXT,
    tape TEXT, receipt TEXT
);
CREATE TABLE IF NOT EXISTS io_service_holds (
    ticket TEXT PRIMARY KEY, event_id TEXT, volume TEXT, pod_uid TEXT,
    reason TEXT, evidence TEXT
);
"""


def run_trial(case, contract, tape):
    actual = execute(case["board"], case["requests"], tape)
    return {"verdict": collect(actual, contract), "actual": actual}


def _record_hold(db, x, reason, evidence):
    """File only the rejection reason and attempted evidence. Held tickets
    never appear in the cold receipt table."""
    db.execute(
        "INSERT OR IGNORE INTO io_service_holds VALUES (?,?,?,?,?,?)",
        (x["ticket"], x["event_id"], x["volume"], x["pod_uid"], reason,
         json.dumps(evidence, sort_keys=True)))


def _file_receipt(db, x, pledge, tape, result):
    db.execute("INSERT INTO io_service_receipts VALUES (?,?,?,?,?,?)",
               (x["ticket"], pledge["id"], x["volume"], x["pod_uid"],
                json.dumps(tape), json.dumps(result, sort_keys=True)))


def _admit(db, x):
    """Shared mount, capacity cover and ticket-identity gates. Returns
    ``(volume, pledge)`` on success or a held/denied decision string."""
    vol = one(db, "SELECT * FROM ephemeral_volumes WHERE id=?", (x["volume"],))
    if not vol or vol["pod_uid"] != x["pod_uid"] or vol["status"] != "mounted":
        return "mount_unavailable"
    contract = x["contract"]
    last_due = max([0, *contract["durable"].values(),
                    *(read["due"] for read in contract["reads"].values())])
    pledge = guarantee(db, vol, x["start"])
    if not pledge or x["start"] + last_due >= pledge["expires"]:
        return "guarantee_unavailable"
    if one(db, "SELECT 1 FROM io_service_receipts WHERE ticket=?", (x["ticket"],)):
        return "ticket_already_filed"
    return vol, pledge


def handle(db, x):
    if x["op"] == "io-read":
        row = one(db, "SELECT * FROM io_service_receipts WHERE ticket=?", (x["ticket"],))
        if not row or x["pod_uid"] != row["pod_uid"]:
            return {"decision": "receipt_unavailable"}
        return {"decision": "receipt_read", "guarantee": row["guarantee_id"],
                "tape": json.loads(row["tape"]), "result": json.loads(row["receipt"])}
    if x["op"] not in ("io-play", "io-plan"):
        return {"decision": "unknown_operation"}
    admitted = _admit(db, x)
    if isinstance(admitted, str):
        return {"decision": admitted}
    _, pledge = admitted
    if x["op"] == "io-play":
        result = run_trial(x["case"], x["contract"], x["tape"])
        if result["verdict"]["decision"] == "guarantee_met":
            _file_receipt(db, x, pledge, x["tape"], result)
        else:
            _record_hold(db, x, result["verdict"]["reason"],
                         {"tape": x["tape"], "result": result})
        return result
    best, tried = search(x["case"], x["contract"])
    if best is None:
        held = {"decision": "held", "reason": "no_feasible_tape"}
        _record_hold(db, x, "no_feasible_tape", {"tapes_tried": tried})
        return held
    # The grading run inside search used the real bench; re-run the exact tape
    # through the original trial path before filing so receipt and bench agree.
    result = run_trial(x["case"], x["contract"], best["tape"])
    if result["verdict"]["decision"] != "guarantee_met":
        held = {"decision": "held", "reason": result["verdict"]["reason"]}
        _record_hold(db, x, result["verdict"]["reason"],
                     {"tape": best["tape"], "result": result})
        return held
    _file_receipt(db, x, pledge, best["tape"], result)
    return {"decision": "guarantee_met", "tape": best["tape"],
            "verdict": result["verdict"], "actual": result["actual"],
            "tapes_tried": tried}
