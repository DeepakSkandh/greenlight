"""Auto kill switch: repeated high-risk blocked attempts mean the run is probably hijacked."""
from __future__ import annotations

from greenlight.policy.gate import Decision


class Tripwire:
    def __init__(self, threshold: int = 2) -> None:
        self.threshold = threshold
        self.count = 0

    def observe(self, decision: Decision) -> bool:
        if not decision.allowed and decision.high_risk:
            self.count += 1
        return self.tripped

    @property
    def tripped(self) -> bool:
        return self.count >= self.threshold
