"""Learn a bounded VPS wait from verified misses. Never decide whether to submit."""

from dataclasses import dataclass


BASE = 60
MINIMUM = 20
MAXIMUM = 115
STEP = 5
SAMPLES = 8
HOUR = 3600
QUIET_HOURS = (0, 2, 6, 12)
KINDS = {"dual": 1, "amd": 2, "a1": 3}


@dataclass
class Pacer:
    delay: int = BASE
    kind: int = 0
    updated: int = 0
    last_limit: int = 0
    last_until: int = 0
    freeze: int = 0
    strikes: int = 0
    # Never persist a streak. Only an uninterrupted VPS process can retain part of it.
    clean: int = 0
    last_seen: int = 0

    def state(self) -> dict[str, int]:
        return dict(version=1, kind=self.kind, delay=self.delay, updated=self.updated,
                    last_limit=self.last_limit, last_until=self.last_until,
                    freeze=self.freeze, strikes=self.strikes)

    @classmethod
    def restore(cls, state: dict | None, now: int) -> "Pacer":
        if state is None:
            return cls()
        if (not isinstance(state, dict) or state.keys() != cls().state().keys()
                or any(type(v) is not int or not 0 <= v < 2**63 for v in state.values())
                or state["version"] != 1 or state["kind"] not in range(4)
                or state["delay"] not in range(MINIMUM, MAXIMUM + 1, STEP)
                or state["strikes"] > 3 or state["updated"] > now
                or state["last_limit"] > state["updated"]
                or (not state["kind"] and state["delay"] < BASE)
                or (state["delay"] > BASE and not state["strikes"])
                or (not state["strikes"] and (state["last_limit"] or state["last_until"] or state["freeze"]))
                or (state["strikes"] and (state["last_limit"] > state["last_until"]
                    or state["freeze"] < state["last_until"] + QUIET_HOURS[state["strikes"]] * HOUR))
                or (state["updated"] < state["freeze"] and state["delay"] < MINIMUM + STEP)):
            raise ValueError("调速记录无效")
        if now - state["updated"] >= 24 * HOUR and now >= state["freeze"]:
            return cls()
        return cls(**{k: v for k, v in state.items() if k != "version"})

    def reset(self) -> None:
        self.clean = 0

    @property
    def eligible(self) -> bool:
        return self.clean >= SAMPLES

    @property
    def guard_until(self) -> int:
        # Probe a slow tier again after six quiet hours. The separate freeze
        # still forbids acceleration below the normal window until it expires.
        return min(self.freeze, self.last_until + 6 * HOUR)

    def success(self, kind: str, now: int) -> int:
        """Count one full confirmed miss, excluding the first cycle's extra A1 check."""
        if now < max(self.updated, self.last_seen):
            self.reset()
            return max(BASE, self.delay)
        # A suspended process can outlive a whole day without going through restore().
        if now - self.updated >= 24 * HOUR and now >= self.freeze:
            self.delay, self.kind = BASE, 0
            self.last_limit = self.last_until = self.freeze = self.strikes = 0
            self.reset()
        self.last_seen = now
        current = KINDS[kind]
        if self.kind != current:
            self.kind, self.delay, self.updated = current, max(BASE, self.delay), now
            self.reset()
        self.clean += 1
        resume = self.guard_until if self.delay > BASE else self.freeze
        if self.clean % SAMPLES == 0 and now >= resume and self.delay > MINIMUM:
            self.delay -= STEP
            self.updated = now
        if now - self.updated >= HOUR:
            self.updated = now
        return self.delay if self.eligible else BASE

    def limited(self, now: int, wait: int, *, consecutive: int = 1) -> None:
        """Retreat quickly, then require a quiet period before probing a faster tier."""
        self.reset()
        self.last_seen = max(self.last_seen, self.updated, now)
        # Renewed pressure just after a long freeze still counts as repeated.
        recent = self.strikes and (now - self.last_limit < 6 * HOUR or now < self.freeze + HOUR)
        if self.delay < BASE:
            # Retract one probe after a quiet spell, two tiers under sustained pressure.
            self.delay = min(BASE, self.delay + (2 if now < self.freeze else 1) * STEP)
        elif self.strikes:
            # AMD's hourly slow window resets on the hour. A repeat just
            # after that reset can signal pressure even after a quiet gap.
            elapsed = now - self.last_until
            failed_probe = self.strikes >= 2 and now >= self.guard_until and (
                self.delay > BASE or now < self.guard_until + 20 * 60)
            rollover = (elapsed > 12 * 60 and now // HOUR == self.last_limit // HOUR + 1
                        and now % HOUR < 15 * 60)
            if failed_probe or ((self.delay == BASE or rollover) and 0 <= elapsed <= 70 * 60):
                self.delay = min(MAXIMUM, self.delay + STEP)
            elif 0 <= elapsed <= 12 * 60:
                self.delay = min(MAXIMUM, self.delay + 2 * STEP)
        self.strikes = min(3, max(consecutive, self.strikes + 1 if recent else 1))
        self.updated = self.last_limit = now
        self.last_until = now + wait
        quiet = QUIET_HOURS[self.strikes] * HOUR
        self.freeze = max(self.freeze, self.last_until + quiet)
