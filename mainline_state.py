"""Strict native mainline snapshots and receipts, independent of transport."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math

from game_client import GameError


PROVIDERS = frozenset({'cs', 'wushuang', 'dream'})
MAX_LEVEL_ID = 2 ** 31 - 1
MAX_WAIT_SECONDS = 24 * 60 * 60


def _integer(value, minimum=0, maximum=MAX_LEVEL_ID):
    return type(value) is int and minimum <= value <= maximum


def _identity(value):
    if type(value) is int and 0 < value < 2 ** 64:
        return str(value)
    if (type(value) is str and 1 <= len(value) <= 20 and value.isascii()
            and value.isdecimal() and 0 < int(value) < 2 ** 64):
        return str(int(value))
    raise GameError('role_shape')


def _seconds(value, *, positive):
    # Guard integer bounds before converting: huge Python integers can overflow
    # math.isfinite, while booleans must never become one second.
    if type(value) is int:
        valid = -MAX_WAIT_SECONDS <= value <= MAX_WAIT_SECONDS
    else:
        valid = type(value) is float and math.isfinite(value) and abs(value) <= MAX_WAIT_SECONDS
    if not valid or (positive and value <= 0):
        raise GameError('mainline_time_shape')
    return value


@dataclass(frozen=True, slots=True)
class MainlineState:
    provider: str
    role_id: str
    server_id: str
    current_level_id: int
    chapter: int

    @property
    def completed_levels(self):
        return self.current_level_id - 1


@dataclass(frozen=True, slots=True)
class MainlineResult:
    success: bool
    current_level_id: int
    next_time: int | float


def parse_mainline_state(body, *, provider, own_role_id, own_server_id=None):
    """Read current level, never tower.id, ordinary role.level or a delta."""
    if type(provider) is not str or provider not in PROVIDERS:
        raise GameError('unsupported')
    if not isinstance(body, Mapping):
        raise GameError('mainline_role_shape')
    role = body.get('role', body)
    if not isinstance(role, Mapping):
        raise GameError('mainline_role_shape')
    role_id, server_id = _identity(role.get('roleId')), _identity(role.get('serverId'))
    if role_id != _identity(own_role_id):
        raise GameError('role_shape')
    if own_server_id is not None and server_id != _identity(own_server_id):
        raise GameError('role_shape')
    level, chapter = role.get('levelId'), role.get('chapter')
    if not _integer(level, 1) or not _integer(chapter):
        raise GameError('mainline_role_shape')
    return MainlineState(provider, role_id, server_id, level, chapter)


def parse_mainline_time(body, *, current_level_id):
    """Bind a server calculation to the freshly observed current level."""
    if (not isinstance(body, Mapping) or not _integer(body.get('currLevel'), 1)
            or body['currLevel'] != current_level_id):
        raise GameError('mainline_time_shape')
    return _seconds(body.get('battleTime'), positive=True)


def parse_mainline_result(body):
    if (not isinstance(body, Mapping) or type(body.get('success')) is not bool
            or not _integer(body.get('currLevel'), 1)):
        raise GameError('mainline_result_shape')
    return MainlineResult(body['success'], body['currLevel'],
                          _seconds(body.get('nextTime'), positive=False))


def mainline_transition(before, after, result):
    """Return a stop reason; None means one independently confirmed victory."""
    if (before.provider != after.provider or before.role_id != after.role_id
            or before.server_id != after.server_id):
        return 'role_shape'
    if after.current_level_id < before.current_level_id or after.chapter < before.chapter:
        return 'mainline_rollback'
    if result.current_level_id != after.current_level_id:
        return 'mainline_progress_unconfirmed'
    if result.next_time < 0:
        return 'mainline_timeout'
    if not result.success:
        return ('mainline_lost' if after.current_level_id == before.current_level_id
                else 'mainline_progress_unconfirmed')
    if after.current_level_id == before.current_level_id:
        return 'mainline_no_progress'
    if after.current_level_id != before.current_level_id + 1:
        return 'mainline_progress_unconfirmed'
    return None
