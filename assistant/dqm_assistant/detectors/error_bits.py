"""Firmware error bits judged by a fixed rule, not by shape against a reference.

The rule is the one in the CRV plot instructions (mu2e-vision crv_real_draft, errorBits):
any of bits 1-7 set on about 1% or more of the ROC headers must be reported; bit 0
(FEBuBMismatch) is set on anything from almost no headers to almost every header depending
on the run, its meaning is not yet established, and it alone is never a reason for BAD.

A shape test (KS) cannot apply that rule: against a reference with no bit-0 entries every run
with bit 0 fails. So `errorBits` is excluded from KS in the config and judged here instead.

The number of ROC headers is the number of entries of `headers_item` (activeFebCount: one
entry per ROC header). Without it the method cannot judge the run (UNSURE).

    - {type: error_bits}                                  # the defaults below
    - {type: error_bits, item: crvStatusDQM/errorBits, headers_item: crvStatusDQM/activeFebCount,
       bits: [1, 2, 3, 4, 5, 6, 7], max_fraction: 0.01}
"""

from __future__ import annotations

from typing import List, Sequence

from dqm_assistant.context import RunContext
from dqm_assistant.detectors import _hc
from dqm_assistant.detectors.base import Detector, register
from dqm_assistant.findings import BAD, GOOD, Finding, MethodCard


@register("error_bits")
class ErrorBitsRule(Detector):
    card = MethodCard(
        name="error_bits",
        compares="fraction of ROC headers with each firmware error bit set vs a fixed limit "
                 "(draft CRV shifter rule; bit 0 FEBuBMismatch ignored)",
        granularity="histogram",
        needs_reference=False,
        blind_spots=("bit 0 (FEBuBMismatch), by design", "errors below the limit"),
        false_alarms=("the limit is a draft guess, not a CRV expert's",),
        calibrated=False,
    )

    def __init__(self, item: str = "crvStatusDQM/errorBits",
                 headers_item: str = "crvStatusDQM/activeFebCount",
                 bits: Sequence[int] = (1, 2, 3, 4, 5, 6, 7), max_fraction: float = 0.01, **options):
        super().__init__(**options)
        self.item, self.headers_item = item, headers_item
        self.bits, self.max_fraction = [int(b) for b in bits], float(max_fraction)
        self.version = f"rule: bits {self.bits} < {self.max_fraction:g} of ROC headers"

    def assess(self, ctx: RunContext) -> List[Finding]:
        if self.item not in ctx.items:
            return []
        fields = _hc.base(self, ctx, self.item, reference=None)
        h, hdr = ctx.hist(self.item), ctx.hist(self.headers_item)
        if h is None or hdr is None:
            return [_hc.unsure(fields, f"{self.item if h is None else self.headers_item} missing")]
        n = float(hdr.values().sum())
        if not n:
            return [_hc.unsure(fields, "no ROC headers in the run")]
        counts = h.values()
        labels = list(h.axes[0]) if hasattr(h.axes[0], "__iter__") else []
        name = lambda b: str(labels[b]) if b < len(labels) else f"bit {b}"
        frac = {name(b): float(counts[b]) / n for b in range(len(counts))}
        worst = max(self.bits, key=lambda b: counts[b] if b < len(counts) else 0)
        score = float(counts[worst]) / n if worst < len(counts) else 0.0
        over = [name(b) for b in self.bits if b < len(counts) and counts[b] / n >= self.max_fraction]
        reading = (f"{', '.join(over)} set on at least {self.max_fraction:.0%} of {n:.0f} ROC headers"
                   if over else
                   f"bits {self.bits[0]}-{self.bits[-1]} all below {self.max_fraction:.0%} of {n:.0f} "
                   f"ROC headers (worst {name(worst)}: {score:.2g}); bit 0 "
                   f"({name(0)}, {frac.get(name(0), 0):.0%}) is not judged")
        return [Finding(flag=BAD if over else GOOD, score=score, threshold=self.max_fraction,
                        evidence={"fraction_of_headers": {k: round(v, 6) for k, v in frac.items()},
                                  "roc_headers": n, "over_limit": over, "reading": reading},
                        **fields)]
