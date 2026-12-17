"""Quota admission and reconciliation in provider percentage points."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Annotated, Self

from pydantic import BaseModel, Field, model_validator

from forge_dashboard.domain.providers import ProviderRoute as ProviderRoute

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
    observed_percent: float = 0


class Reservation(BaseModel):
    repo: str
    kind: str
    job_id: str
    floor: float
    windows: dict[str, Hold]
    dispatched: bool = True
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
            previous_usage = (
                previous.observed.used_percent
                if previous is not None and _same_window(provider, previous.observed, window)
                else 0.0
            )
            credits = self._attribute(provider, label, window, max(0.0, window.used_percent - previous_usage), settling)
            for key, reservation in settling.items():
                self._settle(label, account, reservation, credits.get(key, 0.0))
            account.booked = max(account.booked, window.used_percent)
        self.observed_at = snapshot.observed_at
        for key in settling:
            del self.reservations[key]

    def _attribute(
        self,
        provider: ProviderRoute,
        label: str,
        window: QuotaWindow,
        delta: float,
        settling: Mapping[str, Reservation],
    ) -> dict[str, float]:
        """Assign a provider debit once, sharing a batch debit by its reservation sizes."""
        start = window.resets_at - window.window_seconds
        eligible = {
            key: reservation
            for key, reservation in self.reservations.items()
            if reservation.dispatched and (reservation.ended_at is None or reservation.ended_at > start)
        }
        holds: dict[str, Hold] = {}
        for key, reservation in eligible.items():
            held = reservation.windows.get(label)
            if held is None or not _same_window(provider, held.before, window):
                held = Hold(before=window, percent=held.percent if held is not None else reservation.floor)
            holds[key] = held
            reservation.windows[label] = held

        charged = holds.keys() & settling.keys()
        credits = {key: holds[key].observed_percent for key in charged}
        if not charged:
            charged = set(holds)
        total = sum(holds[key].percent for key in sorted(charged))
        for key in charged:
            held = holds[key]
            observed_percent = held.observed_percent + delta * (held.percent / total)
            eligible[key].windows[label] = held.model_copy(update={"observed_percent": observed_percent})
        return credits

    def _settle(self, label: str, account: WindowAccount, reservation: Reservation, credit: float) -> None:
        window = account.observed
        if reservation.ended_at is not None and reservation.ended_at <= window.resets_at - window.window_seconds:
            return
        held = reservation.windows[label]
        cost = max(held.percent, held.observed_percent)
        estimates = self.estimates.setdefault(reservation.kind, {})
        estimates[label] = max(held.observed_percent, estimates.get(label, 0.0))
        # Retain at least the reserved cost when the provider rounds or delays a debit.
        account.booked += max(0.0, held.percent - credit)
        account.projects[reservation.repo] = account.projects.get(reservation.repo, 0.0) + cost

    def reserve(
        self,
        call_id: str,
        *,
        job_id: str,
        repo: str,
        kind: str,
        policy: QuotaPolicy,
        shares: Mapping[str, float],
        waiting: Collection[str],
        now: float,
    ) -> None:
        holds = self.quote(repo, kind, policy, shares, waiting, now)
        self.reservations[call_id] = Reservation(
            repo=repo, job_id=job_id, kind=kind, floor=policy.initial_call_percent, windows=holds, dispatched=False
        )

    def _spend(self, label: str, account: WindowAccount) -> tuple[float, dict[str, float]]:
        projects = account.projects.copy()
        reserved = 0.0
        for reservation in self.reservations.values():
            hold = reservation.windows.get(label)
            amount = hold.percent if hold is not None else reservation.floor
            observed = hold.observed_percent if hold is not None else 0.0
            reserved += max(0.0, amount - observed)
            projects[reservation.repo] = projects.get(reservation.repo, 0.0) + max(amount, observed)
        return account.booked + reserved, projects

    def priority(self, repo: str, kind: str, policy: QuotaPolicy, share: float) -> float:
        """The largest projected fraction of this project's share spent across its windows."""
        return max(
            (
                (self._spend(label, account)[1].get(repo, 0.0) + self._estimate(kind, label, policy))
                / policy.budget
                / share
                for label, account in self.windows.items()
            ),
            default=policy.initial_call_percent / policy.budget / share,
        )

    def _estimate(self, kind: str, label: str, policy: QuotaPolicy) -> float:
        return max(policy.initial_call_percent, self.estimates.get(kind, {}).get(label, 0.0))

    def quote(
        self,
        repo: str,
        kind: str,
        policy: QuotaPolicy,
        shares: Mapping[str, float],
        waiting: Collection[str],
        now: float,
    ) -> dict[str, Hold]:
        share = shares.get(repo, 0.0)
        if not share:
            raise AdmissionDenied("project allocation is zero")
        holds: dict[str, Hold] = {}
        for label, account in self.windows.items():
            window = account.observed
            if window.resets_at <= now:
                raise AdmissionDenied(f"quota window {label!r} has no current observation")
            estimate = self._estimate(kind, label, policy)
            booked, projects = self._spend(label, account)
            projected = booked + estimate
            if projected > policy.budget:
                raise AdmissionDenied(f"quota ceiling or interactive reserve reached for {label!r}")
            if projected > policy.budget * window.pace(now):
                raise AdmissionDenied(f"quota pace would be exceeded for {label!r}")
            if projects.get(repo, 0.0) + estimate > policy.budget * share:
                protected = sum(
                    max(0.0, policy.budget * shares.get(other, 0.0) - projects.get(other, 0.0))
                    for other in sorted(waiting)
                    if other != repo
                )
                if projected + protected > policy.budget:
                    raise AdmissionDenied(f"project allocation is protected for queued work in {label!r}")
            holds[label] = Hold(before=window, percent=estimate)
        return holds


def _same_window(provider: ProviderRoute, previous: QuotaWindow, current: QuotaWindow) -> bool:
    drift = CLAUDE_RESET_DRIFT_S if provider == "claude" else 0
    return abs(previous.resets_at - current.resets_at) <= drift
