"""Bounded AMD rate statistics in the existing bot journal, with no extra API calls."""

import re
import time
from datetime import datetime, timedelta, timezone

HKT = timezone(timedelta(hours=8))
HISTORY = re.compile(r"<!-- oci-a1-hunter:hours-v1:([0-9,:]{1,1800}) -->")

# Last observed HKT hours before rollout (#143–179). These counts expire just
# like live samples. They are never used outside the original repository.
_START = int(datetime(2026, 12, 18, 20, tzinfo=HKT).timestamp()) // 3600
_SEED = (
    (21, 8), (19, 8), (18, 10), (20, 8), (18, 9), (19, 10), (16, 8),
    (34, 0), (36, 0), (36, 0), (37, 0), (37, 0), (36, 0), (37, 0),
    (35, 0), (36, 0), (36, 0), (37, 0), (37, 0), (37, 0), (36, 0),
    (36, 0), (39, 0), (15, 0),
)


class HourlyProfile:
    """Count explicit AMD misses and 429s. This can tune only eligible fast waits."""

    def __init__(self, repo: str):
        self.buckets = {}
        if repo == "fanshu-520/oci-a1-hunter":
            self.buckets = {_START + i: pair for i, pair in enumerate(_SEED)}
        self._prune()

    def _prune(self):
        current = int(time.time()) // 3600
        self.buckets = {h: pair for h, pair in self.buckets.items() if 0 <= current - h <= 72}
        return current

    def load(self, body: str):
        match = HISTORY.search(body)
        if not match:
            return
        # Never treat timing metadata as evidence of a rejected or accepted request.
        rows = {}
        for row in match[1].split(","):
            if not re.fullmatch(r"[0-9]{1,9}:[0-9]{1,3}:[0-9]{1,3}", row):
                return
            h, n, hits = map(int, row.split(":"))
            if not 0 <= hits <= n or not n or h in rows:
                return
            rows[h] = (n, hits)
        for hour, counts in rows.items():
            # Records are overlapping snapshots. Never sum them or forget a known 429.
            n, hits = self.buckets.get(hour, (0, 0))
            self.buckets[hour] = (max(n, counts[0]), max(hits, counts[1]))
        self._prune()

    def record(self, limited: bool):
        h = self._prune()
        n, hits = self.buckets.get(h, (0, 0))
        if n < 999:
            self.buckets[h] = (n + 1, hits + int(limited))

    def marker(self) -> str:
        self._prune()
        rows = ",".join(f"{h}:{n}:{hits}" for h, (n, hits) in sorted(self.buckets.items()))
        return f"\n<!-- oci-a1-hunter:hours-v1:{rows} -->" if rows else ""

    def window(self) -> tuple[int, int]:
        h = self._prune()
        n, hits = self.buckets.get(h, (0, 0))
        # Live pressure outranks prior days. Require several clean samples
        # before speeding up. A previous day's busy hour is only a weak prior.
        if hits >= 2 and hits * 4 >= n:
            return 100, 130
        if hits:
            return 75, 90
        if n >= 8:
            return 60, 70
        for age in (24, 48, 72):
            total, limited = self.buckets.get(h - age, (0, 0))
            if total >= 10:
                if limited * 4 >= total:
                    return 75, 90
                if not limited:
                    return 60, 70
                break
        return 60, 90

    def describe(self) -> str:
        h = self._prune()
        n, hits = self.buckets.get(h, (0, 0))
        low, high = self.window()
        return (f"香港时间 {(h + 8) % 24:02d} 时，AMD 本小时明确缺货或限流 {n} 次，"
                f"其中 429 共 {hits} 次，连续缺货候选等待 {low}–{high} 秒。")
