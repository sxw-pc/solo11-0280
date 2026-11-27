"""Replay a supplied service tape against a mounted volume and file real receipts."""

import json

from .eviction import guarantee
from .io_guarantee import collect
from .io_media import execute
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS io_service_receipts (
    ticket TEXT PRIMARY KEY, guarantee_id TEXT, volume TEXT, pod_uid TEXT,
    tape TEXT, receipt TEXT
);
"""


def run_trial(case, contract, tape):
    actual = execute(case["board"], case["requests"], tape)
    return {"verdict": collect(actual, contract), "actual": actual}


def handle(db, x):
    if x["op"] == "io-read":
        row = one(db, "SELECT * FROM io_service_receipts WHERE ticket=?", (x["ticket"],))
        if not row or x["pod_uid"] != row["pod_uid"]:
            return {"decision": "receipt_unavailable"}
        return {"decision": "receipt_read", "guarantee": row["guarantee_id"],
                "tape": json.loads(row["tape"]), "result": json.loads(row["receipt"])}
    if x["op"] != "io-play":
        return {"decision": "unknown_operation"}
    vol = one(db, "SELECT * FROM ephemeral_volumes WHERE id=?", (x["volume"],))
    if not vol or vol["pod_uid"] != x["pod_uid"] or vol["status"] != "mounted":
        return {"decision": "mount_unavailable"}
    pledge = guarantee(db, vol, x["start"])
    contract = x["contract"]
    last_due = max([0, *contract["durable"].values(), *(read["due"] for read in contract["reads"].values())])
    if not pledge or x["start"] + last_due >= pledge["expires"]:
        return {"decision": "guarantee_unavailable"}
    if one(db, "SELECT 1 FROM io_service_receipts WHERE ticket=?", (x["ticket"],)):
        return {"decision": "ticket_already_filed"}
    result = run_trial(x["case"], contract, x["tape"])
    if result["verdict"]["decision"] == "guarantee_met":
        db.execute("INSERT INTO io_service_receipts VALUES (?,?,?,?,?,?)",
                   (x["ticket"], pledge["id"], vol["id"], vol["pod_uid"],
                    json.dumps(x["tape"]), json.dumps(result, sort_keys=True)))
    return result
