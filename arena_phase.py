"""Validate arena synchronization without inferring local enrollment rules.

The native client treats isNewPhase as a presentation flag. Successful server
acknowledgement is followed by candidate retrieval, which is authoritative for
whether a normal challenge can proceed. Phase keys are observation only.
"""
from __future__ import annotations

from game_client import GameError


def _bad():
    raise GameError('arena_phase')


def _role_id(value):
    if type(value) is int and 0 < value < 2 ** 64:
        return str(value)
    if (type(value) is str and 1 <= len(value) <= 20 and value.isascii()
            and value.isdecimal() and 0 < int(value) < 2 ** 64):
        return str(int(value))
    _bad()


def parse_arena_phase(body, *, own_role_id, server_time_ms=None):
    """Accept a successful sync; check an explicit role if the server supplies it.

    The transport has already checked the server result code. Missing optional
    protobuf fields, beginner keys, historical keys and isNewPhase do not add
    local eligibility restrictions. The server decides on the next request.
    """
    role_id = _role_id(own_role_id)
    if type(body) is not dict:
        _bad()
    arena = body.get('areaArena')
    if arena is not None and type(arena) is not dict:
        _bad()
    arena = arena or {}
    observed_role = arena.get('roleId')
    if type(observed_role) is bool:
        _bad()
    if observed_role not in (None, 0, '0') and _role_id(observed_role) != role_id:
        _bad()
    phases = arena.get('phaseInfo')
    keys = [key for key in phases if type(key) is str and len(key) <= 64][:100] if type(phases) is dict else []
    flag = body.get('isNewPhase')
    return {'roleId': role_id, 'synchronized': True, 'phaseKeys': keys,
            'isNewPhase': flag if type(flag) is bool else None,
            'scope': 'server_acknowledgement'}
