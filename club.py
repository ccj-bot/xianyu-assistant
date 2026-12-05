"""Own-club roster parsing for the installed Chuangshi 2.50.3 client.

Only legion_getinfo {} is parsed. The caller must obtain own roleId/legionId
from a fresh role query on the SAME account connection and hold its account
lock. The roster response itself has no requesting-account identity echo.
No nickname lookup, automatic deputy selection, or game mutation is exposed.
"""
from __future__ import annotations

import math
import re
import time
from typing import TypedDict

from game_client import GameClient, GameError


CLUB_READ = frozenset({"role_getroleinfo", "legion_getinfo"})
DEFAULT_ROSTER_MAX_AGE = 24 * 60 * 60
_CLOCK_SKEW = 5


class ClubClient(GameClient):
    # Deliberately replace, rather than union with, the base daily allowlist.
    allowed_commands = CLUB_READ


class ClubMember(TypedDict):
    roleId: str
    name: str
    job: int
    online: bool | None
    onlineAt: int | None


class ClubRoster(TypedDict):
    accountId: str
    legionId: str
    name: str
    ownRoleId: str
    fetchedAt: float
    members: list[ClubMember]


def _id(value, kind="club_shape"):
    if type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,29}", value) is None:
        raise GameError(kind)
    return value


def _account(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 256 or
            any(ord(char) < 32 for char in value)):
        raise GameError("club_identity")
    return value


def _name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise GameError("club_shape")
    return value


def _timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise GameError("club_stale")
    return float(value)


def _job(value):
    # The known enum is 1=leader, 2=sbuLeader, 999=member. Preserve other
    # positive raw values for a server variant without guessing its title.
    if type(value) is not int or value <= 0:
        raise GameError("club_shape")
    return value


def _member(raw):
    if not isinstance(raw, dict):
        raise GameError("club_shape")
    online_at = raw.get("online")
    if online_at is not None and (type(online_at) is not int or online_at < -1):
        raise GameError("club_shape")
    return {"roleId": _id(raw.get("roleId")), "name": _name(raw.get("name")),
            "job": _job(raw.get("job")),
            "online": None if online_at is None else online_at == 0,
            "onlineAt": online_at}


def parse_roster(body, *, account_id, own_role_id, legion_id, fetched_at=None) -> ClubRoster:
    """Normalize an own legion_getinfo response; do not merge response types.

    body.info is GDLegion: {id,name,members:{roleId:GDLegionMember}}.
    GDLegionMember uses roleId/name/job/online. Its online field is numeric:
    zero means online; positive values are offline timestamps; -1 has a
    separate client display. Missing/None online stays unknown (None), since
    the live response can omit it for the requesting member. It must not use
    the generated GD class's zero default to manufacture an online signal.
    fetched_at is Unix seconds, not a game server millisecond timestamp.
    """
    account_id = _account(account_id)
    own_role_id = _id(own_role_id, "club_identity")
    legion_id = _id(legion_id, "club_absent")
    if not isinstance(body, dict):
        raise GameError("club_shape")
    info = body.get("info")
    if info is None:
        raise GameError("club_absent")
    if not isinstance(info, dict):
        raise GameError("club_shape")
    if info.get("isDeleted") is True or info.get("id") in (None, 0, "0", ""):
        raise GameError("club_absent")
    if _id(info.get("id")) != legion_id:
        raise GameError("club_identity")
    members = info.get("members")
    if not isinstance(members, dict) or not members or len(members) > 10000:
        raise GameError("club_shape")
    normalized, seen = [], set()
    for key, raw in members.items():
        member = _member(raw)
        role_id = member["roleId"]
        if _id(key) != role_id or role_id in seen:
            raise GameError("club_shape")
        seen.add(role_id)
        normalized.append(member)
    if own_role_id not in seen:
        raise GameError("club_identity")
    return {"accountId": account_id, "legionId": legion_id,
            "name": _name(info.get("name")), "ownRoleId": own_role_id,
            "fetchedAt": _timestamp(time.time() if fetched_at is None else fetched_at),
            "members": normalized}


def validate_target(roster, target_role_id, *, account_id, own_role_id, legion_id,
                    now=None, max_age=DEFAULT_ROSTER_MAX_AGE,allow_self=False) -> ClubMember:
    """Validate a cached or freshly fetched roster and return a member copy.

    Cached selection saves default to a 24-hour TTL. max_age=None disables
    only age expiry, so a persisted follow choice can be rechecked against a
    freshly fetched roster at every run without requiring user re-selection.
    Account, own-role and current-legion binding checks always remain active.
    """
    account_id = _account(account_id)
    own_role_id = _id(own_role_id, "club_identity")
    legion_id = _id(legion_id, "club_absent")
    target_role_id = _id(target_role_id, "club_target")
    if not isinstance(roster, dict):
        raise GameError("club_shape")
    if (roster.get("accountId") != account_id or roster.get("ownRoleId") != own_role_id or
            roster.get("legionId") != legion_id):
        raise GameError("club_identity")
    fetched_at = _timestamp(roster.get("fetchedAt"))
    stamp = _timestamp(time.time() if now is None else now)
    if fetched_at - stamp > _CLOCK_SKEW:
        raise GameError("club_stale")
    if max_age is not None:
        if (type(max_age) not in (int, float) or not math.isfinite(max_age) or max_age <= 0 or
                stamp - fetched_at > max_age):
            raise GameError("club_stale")
    if target_role_id == own_role_id and not allow_self:
        raise GameError("club_self")
    members = roster.get("members")
    if not isinstance(members, list) or not members or len(members) > 10000:
        raise GameError("club_shape")
    _name(roster.get("name"))
    seen, target = set(), None
    for raw in members:
        if not isinstance(raw, dict):
            raise GameError("club_shape")
        role_id = _id(raw.get("roleId"))
        if role_id in seen:
            raise GameError("club_shape")
        seen.add(role_id)
        _name(raw.get("name"))
        _job(raw.get("job"))
        online_at = raw.get("onlineAt")
        if "online" not in raw or "onlineAt" not in raw:
            raise GameError("club_shape")
        if online_at is None:
            if raw["online"] is not None:
                raise GameError("club_shape")
        elif (type(raw["online"]) is not bool or type(online_at) is not int or online_at < -1 or
              raw["online"] != (online_at == 0)):
            raise GameError("club_shape")
        if role_id == target_role_id:
            target = {"roleId": role_id, "name": raw["name"], "job": raw["job"],
                      "online": raw["online"], "onlineAt": online_at}
    if own_role_id not in seen:
        raise GameError("club_identity")
    if target is None:
        raise GameError("club_target")
    return target
