"""Exhaustive fulfillment tape search for tenant I/O work orders.

The planner only decides *when* each registered request is issued and which
writes share a flush batch. Every candidate tape is run through the same
physical :mod:`cloudcourt.io_media` bench, so a tape is accepted solely on the
real bench read sources, read deadlines and durable deadlines checked by
:mod:`cloudcourt.io_guarantee`. Batch membership and read issue timing are
therefore decided inside one search rather than by a fixed write-back policy.

The interface covers at most seven requests, two to three cache slots and
three flush tickets. Among all feasible tapes the search picks the earliest
real finish tick, then the fewest flush tickets, then the lexicographically
smallest action sequence under the stable order in :func:`action_key`.
"""

from itertools import combinations, permutations

from .io_guarantee import collect
from .io_media import MediaHold, ProbeDisk, execute

MAX_REQUESTS = 7
MAX_FLUSH_TICKETS = 3


def action_key(action):
    """Stable total order over tape actions: request names, flush, idle ticks."""
    if isinstance(action, int):
        return (2, action)
    if action == "flush":
        return (1, 0)
    return (0, action)


def legal_orders(requests):
    """All request permutations that honour every ``after`` predecessor."""
    names = tuple(sorted(requests))
    for order in permutations(names):
        position = {name: index for index, name in enumerate(order)}
        if all(position[request["after"]] < position[name]
               for name, request in requests.items() if "after" in request):
            yield order


def build_tape(board, requests, order, flush_after):
    """Earliest legal run for an issue order and a set of flush boundaries.

    A probe disk is driven while the tape is assembled so idle jumps use the
    real controller tick. The tape only idles when the next request has not
    been released yet, and then jumps straight to its release tick: extra
    idle time can never change a read source and only pushes completion later.
    """
    disk = ProbeDisk(board)
    tape = []
    for position, name in enumerate(order):
        request = requests[name]
        if disk.tick < request.get("release", 0):
            tape.append(request["release"])
            disk.tick = request["release"]
        disk.issue(name, request)
        tape.append(name)
        if position in flush_after:
            disk.flush()
            tape.append("flush")
    return tape


def _flush_boundaries(board, write_positions):
    """Every legal flush placement; the final write always closes a batch so
    that every promised write reaches the media."""
    if not write_positions:
        return [frozenset()]
    last = write_positions[-1]
    earlier = write_positions[:-1]
    boundaries = []
    for extra_count in range(min(board["flush_tickets"] - 1, len(earlier)) + 1):
        for extra in combinations(earlier, extra_count):
            boundaries.append(frozenset((last, *extra)))
    return boundaries


def search(case, contract):
    """Search every legal tape and grade it on the real bench.

    Returns ``(best, tried)``. *best* is ``None`` when no tape satisfies the
    contract; otherwise it carries the planned tape together with the actual
    bench result and its verdict. *tried* is the number of candidate tapes the
    bench executed, including on failure, so callers can file it as evidence.
    """
    board = case["board"]
    requests = case["requests"]
    if len(requests) > MAX_REQUESTS:
        raise ValueError("too_many_requests")
    if board["flush_tickets"] > MAX_FLUSH_TICKETS:
        raise ValueError("too_many_flush_tickets")
    best = None
    tried = 0
    for order in legal_orders(requests):
        write_positions = [index for index, name in enumerate(order)
                           if requests[name]["op"] == "write"]
        for flush_after in _flush_boundaries(board, write_positions):
            try:
                tape = build_tape(board, requests, order, flush_after)
            except MediaHold:
                continue
            tried += 1
            actual = execute(board, requests, tape)
            if actual["reason"] is not None:
                continue
            verdict = collect(actual, contract)
            if verdict["decision"] != "guarantee_met":
                continue
            score = (actual["finish"], len(flush_after),
                     tuple(action_key(action) for action in tape))
            if best is None or score < best[0]:
                best = (score, {"tape": tape, "result": actual, "verdict": verdict})
    if best is None:
        return None, tried
    return best[1], tried


def plan(case, contract):
    """Return the optimal feasible tape, or ``None`` when none exists."""
    best, _ = search(case, contract)
    return None if best is None else best["tape"]
