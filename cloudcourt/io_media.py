"""Deterministic disk-head and write-back controller for offline I/O trials."""


class MediaHold(ValueError):
    pass


class ProbeDisk:
    def __init__(self, board):
        self.board = board
        self.tick = 0
        self.head = board["head"]
        self.stable = {sector: (value, "boot") for sector, value in board["initial"].items()}
        self.pending = {}
        self.durable = {}
        self.reads = {}
        self.flushes = []

    def issue(self, name, request):
        if self.tick < request["release"]:
            raise MediaHold("request_not_released")
        sector = request["sector"]
        track = self.board["tracks"][sector]
        self.tick += abs(self.head - track) + 1
        self.head = track
        if request["op"] == "write":
            if sector in self.pending or len(self.pending) == self.board["buffer_slots"]:
                raise MediaHold("dirty_slot_unavailable")
            self.pending[sector] = (request["value"], name)
        else:
            value, source = self.stable[sector]
            self.reads[name] = {"tick": self.tick, "value": value, "source": source}

    def flush(self):
        if not self.pending:
            raise MediaHold("no_dirty_pages")
        if len(self.flushes) == self.board["flush_tickets"]:
            raise MediaHold("flush_tickets_exhausted")
        self.tick += self.board["flush_ticks"]
        self.stable.update(self.pending)
        names = sorted(origin for _, origin in self.pending.values())
        for origin in names:
            self.durable[origin] = self.tick
        self.flushes.append({"tick": self.tick, "writes": names})
        self.pending.clear()


def execute(board, requests, tape):
    disk = ProbeDisk(board)
    issued = set()
    try:
        for action in tape:
            if action == "flush":
                disk.flush()
            elif type(action) is int:
                if action <= disk.tick:
                    raise MediaHold("bad_idle")
                disk.tick = action
            else:
                if action not in requests or action in issued:
                    raise MediaHold("unknown_or_duplicate_request")
                request = requests[action]
                if predecessor := request.get("after"):
                    if predecessor not in issued:
                        raise MediaHold("predecessor_not_issued")
                disk.issue(action, request)
                issued.add(action)
    except MediaHold as error:
        reason = str(error)
    else:
        reason = None
    return {"reason": reason, "finish": disk.tick, "reads": disk.reads, "durable": disk.durable,
            "flushes": disk.flushes, "stable": {sector: list(page) for sector, page in disk.stable.items()}}
