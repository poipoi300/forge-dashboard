"""Quota admission and reconciliation in provider percentage points."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, model_validator

ProviderRoute = Literal["claude", "codex", "grok"]
Percent = Annotated[float, Field(strict=True, ge=0, le=100)]
Timestamp = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
WindowLabel = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:/@() -]{1,80}$")]

MAX_AGE_S = 300
# The native Claude feed can move a reset timestamp by a fraction of a second between reads.
CLAUDE_RESET_DRIFT_S = 2
CODEX_WINDOW = re.compile(r"(?P<bucket>[A-Za-z0-9._:/@-]+)/(?:primary|secondary)(?: \([\d.]+m\))?")
SOURCES: dict[ProviderRoute, str] = {
    "claude": "Claude native get_usage",
    "codex": "Codex account/rateLimits/read",
    "grok": "Grok subscription billing API",
}


class AdmissionDenied(Exception):
    """The policy has insufficient evidence or budget to dispatch a call."""


class QuotaPolicy(BaseModel, frozen=True, extra="forbid"):
    ceiling_percent: Percent = Field(90, title="Quota ceiling (%)")
    interactive_reserve_percent: Percent = Field(10, title="Interactive reserve (%)")
    initial_call_percent: Percent = Field(2, gt=0, title="Minimum reservation (%)")
    required_windows: tuple[WindowLabel, ...] = Field(
        (), description="Additional required window labels, including model-specific limits."
    )

    @model_validator(mode="after")
    def _check_budget(self) -> Self:
        if self.interactive_reserve_percent >= self.ceiling_percent:
            raise ValueError("interactive reserve must be smaller than the ceiling")
        return self

    @property
    def budget(self) -> float:
        return self.ceiling_percent - self.interactive_reserve_percent


class QuotaWindow(BaseModel, frozen=True):
    label: WindowLabel
    used_percent: Percent
    resets_at: Timestamp
    window_seconds: Timestamp

    def pace(self, now: float) -> float:
        return 1 - (self.resets_at - now) / self.window_seconds


class QuotaSnapshot(BaseModel, frozen=True):
    source: str
    observed_at: Timestamp
    windows: tuple[QuotaWindow, ...]
    error: str | None = None
    historical: bool = False
    ordinary_usage_allowed: bool | None = None
    limit_reached: bool = False

    def current_windows(self, provider: ProviderRoute, now: float) -> dict[str, QuotaWindow]:
        if (
            self.source != SOURCES[provider]
            or self.error is not None
            or self.historical
            or not 0 <= now - self.observed_at <= MAX_AGE_S
        ):
            raise AdmissionDenied("quota observation is unavailable or stale")
        windows: dict[str, QuotaWindow] = {}
        for window in self.windows:
            if not self.observed_at < window.resets_at or window.resets_at <= now or window.pace(self.observed_at) < 0:
                raise AdmissionDenied(f"quota window {window.label!r} has no current observation")
            label = _window_key(provider, window)
            if label in windows:
                raise AdmissionDenied(f"duplicate quota window {label!r}")
            windows[label] = window

        if provider == "claude":
            required = {"5h", "7d"}
        elif provider == "codex":
            required = {"codex/300m", "codex/10080m"}
        else:
            if not {"Weekly", "Monthly"} & windows.keys():
                raise AdmissionDenied("missing Grok subscription window")
            required = set()
        if missing := required - windows.keys():
            raise AdmissionDenied(f"missing quota windows: {', '.join(sorted(missing))}")
        return windows


def _window_key(provider: ProviderRoute, window: QuotaWindow) -> str:
    if provider != "codex":
        return window.label
    if match := CODEX_WINDOW.fullmatch(window.label):
        return f"{match['bucket']}/{window.window_seconds / 60:g}m"
    raise AdmissionDenied("unrecognized Codex quota window")


class WindowAccount(BaseModel):
    observed: QuotaWindow
    booked: float = 0
    projects: dict[str, float] = Field(default_factory=dict)


class Hold(BaseModel, frozen=True):
    before: QuotaWindow
    percent: float


class Reservation(BaseModel):
    repo: str
    kind: str
    job_id: str
    floor: float
    windows: dict[str, Hold]
    ended_at: float | None = None


class QuotaLedger(BaseModel):
    """All reservations and reconciled counters for one provider account."""

    observed_at: float = 0
    windows: dict[str, WindowAccount] = Field(default_factory=dict)
    reservations: dict[str, Reservation] = Field(default_factory=dict)
    estimates: dict[str, dict[str, float]] = Field(default_factory=dict)

    def reconcile(self, snapshot: QuotaSnapshot, provider: ProviderRoute, policy: QuotaPolicy, now: float) -> None:
        observed = snapshot.current_windows(provider, now)
        if snapshot.observed_at < self.observed_at:
            raise AdmissionDenied("quota observation predates the last accepted observation")
        if missing := (self.windows.keys() | set(policy.required_windows)) - observed.keys():
            raise AdmissionDenied(f"missing quota windows: {', '.join(sorted(missing))}")

        settling = {
            key: hold
            for key, hold in self.reservations.items()
            if hold.ended_at is not None and hold.ended_at < snapshot.observed_at
        }
        for label, window in observed.items():
            previous = self.windows.get(label)
            if previous is None:
                account = WindowAccount(observed=window, booked=window.used_percent)
            elif _same_window(provider, previous.observed, window):
                reset = min(window.resets_at, previous.observed.resets_at)
                if reset <= now:
                    raise AdmissionDenied(f"quota window {label!r} has no current observation")
                window = window.model_copy(
                    update={
                        "used_percent": max(window.used_percent, previous.observed.used_percent),
                        "resets_at": reset,
                    }
                )
                account = previous.model_copy(update={"observed": window}, deep=True)
            elif previous.observed.resets_at <= snapshot.observed_at and window.resets_at > previous.observed.resets_at:
                account = WindowAccount(observed=window)
            else:
                raise AdmissionDenied(f"quota window {label!r} changed before its previous reset")
            self.windows[label] = account
            for reservation in settling.values():
                self._settle(provider, label, account, reservation)
            account.booked = max(account.booked, window.used_percent)
        self.observed_at = snapshot.observed_at
        for key in settling:
            del self.reservations[key]

    def _settle(self, provider: ProviderRoute, label: str, account: WindowAccount, reservation: Reservation) -> None:
        window = account.observed
        if reservation.ended_at is not None and reservation.ended_at <= window.resets_at - window.window_seconds:
            return
        held = reservation.windows.get(label)
        cost = held.percent if held is not None else reservation.floor
        if held is not None and _same_window(provider, held.before, window):
            delta = max(0.0, window.used_percent - held.before.used_percent)
            estimates = self.estimates.setdefault(reservation.kind, {})
            estimates[label] = max(delta, estimates.get(label, 0.0))
            cost = max(cost, delta)
        # Retain at least the reserved cost when the provider rounds or delays a debit.
        account.booked += held.percent if held is not None else reservation.floor
        account.projects[reservation.repo] = account.projects.get(reservation.repo, 0.0) + cost

    def reserve(
        self, call_id: str, *, job_id: str, repo: str, kind: str, policy: QuotaPolicy, share: float, now: float
    ) -> None:
        holds: dict[str, Hold] = {}
        for label, account in self.windows.items():
            window = account.observed
            estimate = max(policy.initial_call_percent, self.estimates.get(kind, {}).get(label, 0.0))
            reserved = project_reserved = 0.0
            for active in self.reservations.values():
                held = active.windows.get(label)
                amount = held.percent if held is not None else active.floor
                reserved += amount
                if active.repo == repo:
                    project_reserved += amount
            projected = account.booked + reserved + estimate
            if projected > policy.budget:
                raise AdmissionDenied(f"quota ceiling or interactive reserve reached for {label!r}")
            if projected > policy.budget * window.pace(now):
                raise AdmissionDenied(f"quota pace would be exceeded for {label!r}")
            if account.projects.get(repo, 0.0) + project_reserved + estimate > policy.budget * share:
                raise AdmissionDenied(f"project allocation reached for {label!r}")
            holds[label] = Hold(before=window, percent=estimate)
        self.reservations[call_id] = Reservation(
            repo=repo, job_id=job_id, kind=kind, floor=policy.initial_call_percent, windows=holds
        )


def _same_window(provider: ProviderRoute, previous: QuotaWindow, current: QuotaWindow) -> bool:
    drift = CLAUDE_RESET_DRIFT_S if provider == "claude" else 0
    return abs(previous.resets_at - current.resets_at) <= drift
