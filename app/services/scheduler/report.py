from collections import Counter
from dataclasses import dataclass, field


@dataclass
class TickReport:
    """What one pass did. Reasons are codes, so it is safe to log."""

    persisted: bool
    planned: int = 0
    enqueued: int = 0
    dispatched: int = 0
    dispatch_failed: int = 0
    deferred_by_capacity: int = 0
    awaiting_score: int = 0
    assigned: int = 0
    skipped: Counter = field(default_factory=Counter)
    held: Counter = field(default_factory=Counter)
    swept: Counter = field(default_factory=Counter)
    settled: Counter = field(default_factory=Counter)

    def lines(self) -> list[str]:
        mode = "wrote to the database" if self.persisted else "DRY RUN: nothing was kept"
        out = [
            mode,
            f"planned {self.planned} new reminder(s), queued {self.enqueued} call(s), "
            f"handed over {self.dispatched}, {self.dispatch_failed} failed to hand over",
        ]
        for name in ("skipped", "held", "swept", "settled"):
            counter = getattr(self, name)
            if counter:
                out.append(f"{name}: " + ", ".join(f"{k} {v}" for k, v in sorted(counter.items())))
        if self.deferred_by_capacity:
            out.append(f"deferred by capacity: {self.deferred_by_capacity}")
        if self.awaiting_score:
            out.append(f"WAITING FOR THE SCORER: {self.awaiting_score} finished call(s) have no verdict yet")
        if self.assigned:
            out.append(f"assigned {self.assigned} follow-up(s)")
        return out
