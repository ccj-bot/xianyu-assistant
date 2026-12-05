"""Pure gates for ten-sparring qualification, without clock reads or commands.

The caller binds results to a matched opponent and maps draws, timeouts and
unresolved outcomes to None. Six wins meet the rule, never guarantee victory.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
from fractions import Fraction
import math

from battle_daily import ArenaTarget


SPAR_TRIALS = 10
MIN_WINS = 6
TICKET_RESERVE = 10
BJ = dt.timezone(dt.timedelta(hours=8))


def _integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


@dataclass(frozen=True, slots=True)
class ArenaPolicy:
    target_rank: int
    max_battles: int | None = None
    max_candidates: int | None = None

    def __post_init__(self):
        if (not _integer(self.target_rank, 1, 1_000_000)
                or (self.max_battles is not None and not _integer(self.max_battles, 1, 100))
                or (self.max_candidates is not None and not _integer(self.max_candidates, 1, 100))):
            raise ValueError('arena_policy_invalid')


def normalize_arena_policy(raw):
    """Run to the user's goal by default; retain explicitly requested old limits."""
    if (not isinstance(raw, Mapping) or 'targetRank' not in raw
            or set(raw) - {'targetRank', 'maxBattles', 'maxCandidates'}):
        raise ValueError('arena_policy_invalid')
    return ArenaPolicy(raw['targetRank'], raw.get('maxBattles'), raw.get('maxCandidates'))


@dataclass(frozen=True, slots=True)
class SparringSummary:
    trials: int
    wins: int
    losses: int
    unknown: int
    complete: bool
    qualified: bool | None


def evaluate_sparring(results) -> SparringSummary:
    """Require exactly ten explicit bools; every non-bool stays unknown.

    True is a confirmed win, False a confirmed loss. The caller supplies None
    for draws, timeouts and unresolved outcomes. Six early wins cannot qualify
    an incomplete batch. Values beyond ten also invalidate a batch.
    """
    if not isinstance(results, Sequence) or isinstance(results, (str, bytes)):
        return SparringSummary(0, 0, 0, SPAR_TRIALS, False, None)
    sample = results[:SPAR_TRIALS]
    wins = sum(value is True for value in sample)
    losses = sum(value is False for value in sample)
    unknown = SPAR_TRIALS - wins - losses
    complete = len(results) == SPAR_TRIALS and unknown == 0
    return SparringSummary(len(results), wins, losses, unknown, complete,
                           wins >= MIN_WINS if complete else None)


@dataclass(frozen=True, slots=True)
class SparringCandidate:
    target: ArenaTarget
    batch_id: str
    results: tuple[bool | None, ...]


def _role_id(value):
    if type(value) is int:
        return str(value) if 0 < value < 2 ** 64 else None
    if (type(value) is str and 1 <= len(value) <= 20 and value.isascii()
            and value.isdecimal() and 0 < int(value) < 2 ** 64):
        return str(int(value))
    return None


def _power(value):
    if type(value) is int and value > 0:
        return Fraction(value)
    if type(value) is float and math.isfinite(value) and value > 0:
        return Fraction(value)
    return None


def choose_sparring_target(candidates: Sequence[SparringCandidate], *, batch_id,
                           own_role_id, excluded_role_ids=()) -> SparringCandidate | None:
    """Choose only a qualified opponent in this batch, with no power cap.

    More wins rank first, then known positive power ascending, then numeric
    role ID for deterministic ties. Unknown power does not disqualify a
    candidate that completed ten trials and met the six-win threshold.
    """
    if type(batch_id) is not str or not 1 <= len(batch_id) <= 128:
        raise ValueError('arena_batch_invalid')
    own_id = _role_id(own_role_id)
    if own_id is None:
        raise ValueError('arena_identity_invalid')
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
        raise ValueError('arena_candidates_invalid')
    excluded = {identity for value in excluded_role_ids
                if (identity := _role_id(value)) is not None}
    excluded.add(own_id)
    eligible = []
    for candidate in candidates:
        if (not isinstance(candidate, SparringCandidate) or candidate.batch_id != batch_id
                or not isinstance(candidate.target, ArenaTarget)):
            continue
        role_id = _role_id(candidate.target.role_id)
        if role_id is None or role_id in excluded:
            continue
        summary = evaluate_sparring(candidate.results)
        if summary.qualified is not True:
            continue
        power = _power(candidate.target.power)
        key = (-summary.wins, power is None, power if power is not None else 0, int(role_id))
        eligible.append((key, candidate))
    return min(eligible, key=lambda row: row[0])[1] if eligible else None


def arena_stop_reason(*, rank, tickets_remaining, server_time_ms, battles,
                      policy: ArenaPolicy) -> str | None:
    """Check actual rank, current ticket reserve, server time and run bound.

    The gate requires tickets > 10 and Beijing time 06:00 <= time < 22:00.
    The caller supplies server epoch milliseconds; host time is never read.
    """
    if not isinstance(policy, ArenaPolicy):
        raise ValueError('arena_policy_invalid')
    if not _integer(rank, 0, 2 ** 63 - 1):
        return 'arena_rank_unknown'
    if 0 < rank <= policy.target_rank:
        return 'arena_target_reached'
    if type(tickets_remaining) is not int or tickets_remaining < 0:
        return 'arena_tickets_unknown'
    if tickets_remaining <= TICKET_RESERVE:
        return 'arena_ticket_reserve'
    if type(server_time_ms) is not int or server_time_ms <= 0:
        return 'arena_clock_unknown'
    try:
        seconds, milliseconds = divmod(server_time_ms, 1000)
        local = dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).replace(
            microsecond=milliseconds * 1000).astimezone(BJ)
    except (OverflowError, OSError, ValueError):
        return 'arena_clock_unknown'
    if not 6 <= local.hour < 22:
        return 'arena_outside_hours'
    if type(battles) is not int or battles < 0:
        return 'arena_state_unknown'
    if policy.max_battles is not None and battles >= policy.max_battles:
        return 'arena_battle_limit'
    return None
