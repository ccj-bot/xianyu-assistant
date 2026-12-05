"""Offline tower/arena parsers for the independently inspected CS/WS clients.

No transport, writes, purchases, team changes or invented configuration values.
Inputs are decoded response bodies and complete role snapshots, not SyncResp
deltas. See docs/ARENA_RUN_EVIDENCE.md for static evidence and live-test boundaries.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math


PROVIDERS = frozenset({'cs', 'wushuang'})
ARENA_FREE_STAT = 'area:arena:last'
ARENA_TEAM_TYPE = 1


class BattleDataError(ValueError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def _provider(provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise BattleDataError('unsupported_provider')
    return provider


def _map(value, kind):
    if not isinstance(value, Mapping):
        raise BattleDataError(kind)
    return value


def _uint(value, kind, *, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise BattleDataError(kind)
    return value


def _role_id(value):
    if type(value) is int and 0 < value < 2 ** 64:
        return str(value)
    if (isinstance(value, str) and 1 <= len(value) <= 20 and value.isascii()
            and value.isdigit() and 0 < int(value) < 2 ** 64):
        return str(int(value))
    raise BattleDataError('role_identity')


def _role(body):
    body = _map(body, 'role_shape')
    role = _map(body.get('role', body), 'role_shape')
    _role_id(role.get('roleId'))
    return role


def probe_plan(provider):
    """Read-path metadata only; obtain role_getroleinfo via SessionHub first.

    arena_startarea and opponent refresh/matching are intentionally absent:
    their state effects cannot be described as read-only from static evidence.
    """
    _provider(provider)
    return [
        ('tower_getinfo', '爬塔状态', {}),
        ('arena_getbattlerecord', '竞技场战报', {}),
        ('arena_getarearank', '竞技场个人排名',
         {'rankType': 2, 'minRank': 0, 'maxRank': 0}),
        ('team_getallteam', '已有阵容', {}),
    ]


@dataclass(frozen=True)
class TowerState:
    provider: str
    role_id: str
    stage_id: int
    energy: int
    energy_recovery_time: int
    reward_ids: frozenset[int]
    has_battle_team: bool

    @property
    def pending_reward_id(self):
        if self.stage_id > 0 and self.stage_id % 10 == 0:
            reward_id = self.stage_id // 10
            if reward_id not in self.reward_ids:
                return reward_id
        return None


def parse_tower(body, *, provider):
    provider = _provider(provider)
    role = _role(body)
    tower = _map(role.get('tower'), 'tower_shape')
    rewards = _map(tower.get('reward'), 'tower_rewards')
    keys = set()
    for key in rewards:
        if type(key) is int:
            number = _uint(key, 'tower_rewards')
        elif isinstance(key, str) and key.isascii() and key.isdigit() and str(int(key)) == key:
            number = int(key)
        else:
            raise BattleDataError('tower_rewards')
        if number in keys:
            raise BattleDataError('tower_rewards')
        keys.add(number)
    team = _map(role.get('battleTeam'), 'tower_team')
    return TowerState(provider, _role_id(role['roleId']),
        _uint(tower.get('id'), 'tower_stage'),
        _uint(tower.get('energy'), 'tower_energy'),
        _uint(tower.get('energyRecoveryTime'), 'tower_recovery'),
        frozenset(keys), bool(team))


@dataclass(frozen=True)
class ArenaFreeState:
    provider: str
    role_id: str
    used_today: int
    free_remaining: int
    counter_time: int


def parse_arena_free(body, *, provider, max_free_num, now_s, day_start_s, day_end_s):
    """Mirror the client's dated free-use counter with explicit game-day bounds.

    Callers must supply the current provider's verified dynamic limit and game
    server clock/day interval. This module never uses the host clock, a guessed
    daily limit, or package version as a substitute. Missing entries in existing
    full statistics maps follow the client's explicit zero default.
    """
    provider = _provider(provider)
    limit = _uint(max_free_num, 'arena_free_config')
    now = _uint(now_s, 'arena_clock')
    start = _uint(day_start_s, 'arena_clock')
    end = _uint(day_end_s, 'arena_clock')
    if not start <= now < end:
        raise BattleDataError('arena_clock')
    role = _role(body)
    counts = _map(role.get('statistics'), 'arena_statistics')
    times = _map(role.get('statisticsTime'), 'arena_statistics')
    stamp = _uint(times.get(ARENA_FREE_STAT, 0), 'arena_counter_time')
    count = _uint(counts.get(ARENA_FREE_STAT, 0), 'arena_counter')
    if stamp > now:
        raise BattleDataError('arena_counter_time')
    used = count if stamp > 0 and start <= stamp < end else 0
    return ArenaFreeState(provider, _role_id(role['roleId']), used, max(0, limit - used), stamp)


@dataclass(frozen=True)
class ArenaTarget:
    role_id: str
    name: str | None
    power: int | float | None
    score: int | float | None


def _number_or_none(value, kind):
    if value is None:
        return None
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise BattleDataError(kind)
    return value


def parse_arena_targets(body, *, provider, own_role_id):
    """Parse a supplied matching response without selecting or refreshing it."""
    _provider(provider)
    own = _role_id(own_role_id)
    rows = _map(body, 'arena_targets').get('roleList')
    if not isinstance(rows, list) or len(rows) > 100:
        raise BattleDataError('arena_targets')
    result, seen = [], set()
    for row in rows:
        row = _map(row, 'arena_targets')
        role_id = _role_id(row.get('roleId'))
        if role_id == own or role_id in seen:
            raise BattleDataError('arena_target_identity')
        seen.add(role_id)
        info = _map(row.get('info'), 'arena_targets')
        name = info.get('name')
        if name is not None and (not isinstance(name, str) or len(name) > 80):
            raise BattleDataError('arena_targets')
        result.append(ArenaTarget(role_id, name,
            _number_or_none(info.get('power'), 'arena_targets'),
            _number_or_none(row.get('score'), 'arena_targets')))
    return tuple(result)


@dataclass(frozen=True)
class BattleOutcome:
    provider: str
    is_win: bool
    timed_out: bool | None


def parse_battle_result(body, *, provider):
    """Only the active FightService response's battleData.result is accepted."""
    provider = _provider(provider)
    data = _map(_map(body, 'battle_result').get('battleData'), 'battle_result')
    result = _map(data.get('result'), 'battle_result')
    win = result.get('isWin')
    if type(win) is not bool:
        raise BattleDataError('battle_result')
    timeout = result.get('isTimeout')
    if timeout is not None and (type(timeout) is not int or timeout not in (0, 1)):
        raise BattleDataError('battle_result')
    return BattleOutcome(provider, win, None if timeout is None else bool(timeout))


def tower_preflight(state, *, max_stage_id=None):
    """Return a stop reason or None; config absence never licenses a battle."""
    if max_stage_id is None:
        return 'tower_config_missing'
    maximum = _uint(max_stage_id, 'tower_config', positive=True)
    if state.stage_id >= maximum:
        return 'tower_max_stage'
    if state.energy <= 0:
        return 'tower_energy_empty'
    if not state.has_battle_team:
        return 'tower_team_empty'
    if state.pending_reward_id is not None:
        return 'tower_reward_pending'
    return None


def tower_stop_after(before, after, outcome, *, max_stage_id=None):
    """Continue only after server victory plus exactly one confirmed new stage.

    A failed/unknown request has no outcome and must be stopped by the runner;
    this helper never fabricates victory or replays a request. Resource cost is
    not inferred from an energy delta because recovery can occur concurrently.
    """
    if (before.provider != after.provider or before.provider != outcome.provider
            or before.role_id != after.role_id):
        return 'battle_identity_changed'
    if outcome.timed_out is True:
        return 'battle_timeout'
    if not outcome.is_win:
        return 'battle_lost'
    if after.stage_id != before.stage_id + 1:
        return 'tower_progress_unconfirmed'
    return tower_preflight(after, max_stage_id=max_stage_id)
