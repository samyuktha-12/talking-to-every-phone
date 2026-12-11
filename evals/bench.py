"""P50/P95 time-to-first-audio per network profile.

1. In the client, pick a Profile (normal, slow-3g, 4g-venue, hotspot) before each run.
2. Talk to it 10+ times per profile.
3. Click "Export metrics" to download ttfa-*.jsonl.
4. python -m evals.bench ttfa-*.jsonl

Use these numbers on slide 13 instead of the illustrative budget.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def main(paths: list[str]) -> int:
    if not paths:
        print(__doc__)
        return 1
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for path in paths:
        for line in open(path, encoding="utf-8"):
            if line.strip():
                s = json.loads(line)
                groups[(s.get("kind", "ttfa"), s.get("profile", "?"))].append(int(s["ms"]))
    print(f"{'metric':8} {'profile':10} {'n':>4} {'P50':>7} {'P95':>7} {'min':>6} {'max':>6}")
    for (kind, prof), xs in sorted(groups.items()):
        print(f"{kind:8} {prof:10} {len(xs):4d} {pct(xs, .5):6d}ms {pct(xs, .95):6d}ms {min(xs):5d} {max(xs):5d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
