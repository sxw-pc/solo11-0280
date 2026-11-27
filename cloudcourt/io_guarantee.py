"""Decide tenant I/O service guarantees from durable media receipts."""


def collect(result, contract):
    if result["reason"] is not None:
        return {"decision": "held", "reason": result["reason"]}
    for name, rule in sorted(contract["reads"].items()):
        got = result["reads"].get(name)
        if got is None:
            return {"decision": "held", "reason": "missing_probe", "request": name}
        if got["tick"] > rule["due"]:
            return {"decision": "held", "reason": "late_probe", "request": name, "tick": got["tick"]}
        if got["source"] != rule["source"]:
            return {"decision": "held", "reason": "wrong_durable_source", "request": name, "source": got["source"]}
    for name, due in sorted(contract["durable"].items()):
        if name not in result["durable"]:
            return {"decision": "held", "reason": "not_durable", "request": name}
        if result["durable"][name] > due:
            return {"decision": "held", "reason": "late_durable", "request": name, "tick": result["durable"][name]}
    return {"decision": "guarantee_met", "reads": result["reads"], "durable": result["durable"]}
