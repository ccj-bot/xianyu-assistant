"""Read-only activity discovery from the installed Chuangshi 2.50.3 client.

Static client compatibility is not a live-server capability claim.  In
particular, Payload (蟠桃) has no read-only full-map query in this client:
its initial map arrives after enterBf, which is deliberately excluded here.
There are no game mutations or automatic activity/session connections.
"""
from __future__ import annotations

import copy
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit, urlunsplit

from game_client import GameClient, GameError


@dataclass(frozen=True)
class ActivitySpec:
    key: str
    label: str
    service: str
    entry_command: str
    id_field: str
    snapshot_command: str | None


CATALOG = MappingProxyType({
    "salt": ActivitySpec("salt", "盐场", "war", "legion_getbattlefield",
                         "battlefieldId", "war_getbattlefieldinfo"),
    "flag": ActivitySpec("flag", "夺旗", "war", "legion_getbattlefield",
                         "battlefieldId", "war_getbattlefieldinfo"),
    "peach": ActivitySpec("peach", "蟠桃", "payload", "legion_getpayloadbf",
                          "bfId", None),
    # Moon is a separate client activity; do not mistake its rabbit/tree
    # state machine for Payload simply because both appear in Sky entrances.
    "moon": ActivitySpec("moon", "Moon 活动", "moon", "legion_getmoonbf", "bfId", None),
})

READ_SCOPES = MappingProxyType({
    "main": frozenset({"legion_getbattlefield", "legion_getpayloadbf",
                       "legion_getpayloadtask", "legion_getmoonbf"}),
    "war": frozenset({"war_getbattlefieldinfo", "war_getteaminfo"}),
    "payload": frozenset({"payload_getteaminfo"}),
})
READ_ONLY_COMMANDS = frozenset().union(*READ_SCOPES.values())


class ActivityReadClient(GameClient):
    """Use one explicitly chosen service scope, without inherited daily writes."""

    allowed_commands = READ_ONLY_COMMANDS

    def __init__(self, credentials, *, scope="main", connector=None):
        if scope not in READ_SCOPES:
            raise ValueError("Unknown activity service scope")
        super().__init__(credentials, connector=connector)
        self.scope = scope
        self.allowed_commands = READ_SCOPES[scope]


def _text(value, *, limit=256):
    return isinstance(value, str) and len(value) <= limit


def _spec(activity):
    try:
        return CATALOG[activity]
    except (KeyError, TypeError):
        raise GameError("activity_unsupported") from None


@dataclass(frozen=True)
class ActivityEntry:
    spec: ActivitySpec
    info: Mapping
    battlefield_id: str
    current_mode: str
    ended: bool | None
    role_bf_state: str | None

    @property
    def matches_requested_mode(self):
        if self.spec.key == "flag":
            return self.current_mode == "flag"
        if self.spec.key == "salt":
            return self.current_mode == "war"
        return True

    def summary(self):
        """No tokens, routing SID, or original login data in UI/log summaries."""
        times = {key: value if type(value) in (int, float) else None
                 for key in ("signupStartTime", "signupEndTime", "readyTime",
                             "startTime", "endTime")
                 for value in (self.info.get(key),)}
        return {"activity": self.spec.key, "label": self.spec.label,
                "service": self.spec.service, "currentMode": self.current_mode,
                "matchesRequestedMode": self.matches_requested_mode,
                "battlefieldId": self.battlefield_id,
                "phase": self.info.get("phase", self.info.get("monthPhase")),
                "type": self.info.get("type"),
                "mapType": self.info.get("legionWarMapType"),
                "hasBattlefield": bool(self.battlefield_id),
                "directService": bool(self.info.get("sid")),
                "canEnterWar": self.info.get("canEnterWar"),
                "ended": self.ended, "roleBfState": self.role_bf_state,
                "readOnlySnapshot": self.spec.snapshot_command is not None,
                "compatibility": "client-static; live verification required",
                **times}


def parse_entry(activity, body):
    spec = _spec(activity)
    if not isinstance(body, dict):
        raise GameError("activity_shape")
    info = body.get("info")
    if info is None:
        info = {}
    if not isinstance(info, dict):
        raise GameError("activity_shape")
    field_id = info.get(spec.id_field, "")
    if not _text(field_id):
        raise GameError("activity_shape")
    mode = spec.service
    if spec.service == "war":
        # EMLegionWarType.flag = 6, Configs.LegionWarMapType.FLAG_MAP = 2.
        # Do not confuse the generic battlefield's mapId with mapType.
        mode = "flag" if info.get("type") == 6 or info.get("legionWarMapType") == 2 else "war"
    ended = body.get("ended")
    role_state = body.get("roleBfState")
    return ActivityEntry(spec, MappingProxyType(copy.deepcopy(info)), field_id, mode,
                         ended if type(ended) is bool else None,
                         role_state if _text(role_state) else None)


async def read_entry(client, activity):
    """Discover only the server-selected current field; never enumerate IDs."""
    spec = _spec(activity)
    return parse_entry(activity, await client.request(spec.entry_command, {}))


async def read_peach_tasks(client):
    body = await client.request("legion_getpayloadtask", {})
    if not isinstance(body, dict) or not isinstance(body.get("payloadTask"), dict):
        raise GameError("activity_shape")
    task = body["payloadTask"]
    if not all(isinstance(task.get(k), dict) for k in ("taskMap", "progressMap")):
        raise GameError("activity_shape")
    return {"phase": task.get("phase"), "selfPoint": task.get("selfPoint"),
            "legionPoint": task.get("legionPoint"),
            "firstLegionId": body.get("firstLegionId"),
            "taskMap": copy.deepcopy(task["taskMap"]),
            "progressMap": copy.deepcopy(task["progressMap"])}


def _require_field(entry):
    if not isinstance(entry, ActivityEntry) or not entry.battlefield_id:
        raise GameError("activity_absent")
    if not entry.matches_requested_mode:
        raise GameError("activity_mode")


def activity_credentials(credentials, entry):
    """Prepare service credentials without connecting or refreshing the token.

    A nonempty sid enables the client's Direct path.  Without one, the client
    uses the existing main connection even when domainName is present.
    Exact native-loopback aliases come from the decoded public relay config;
    all other local destinations are refused.  GameClient still resolves and
    validates public DNS addresses when a caller explicitly opens a connection.
    """
    _require_field(entry)
    if entry.spec.service not in ("war", "payload"):
        raise GameError("activity_route_unverified")
    result = {**credentials, "extras": dict(credentials.get("extras", {}))}
    result["extras"].pop("sid2", None)
    sid = entry.info.get("sid", "")
    if not _text(sid, limit=160):
        raise GameError("endpoint")
    if not sid:
        return result
    result["extras"]["sid2"] = sid
    destination = entry.info.get("domainName", "")
    if not _text(destination, limit=2048):
        raise GameError("endpoint")
    if not destination:
        return result
    if "://" not in destination:
        destination = "ws://" + destination
    try:
        parts = urlsplit(destination)
        host, port = parts.hostname, parts.port
        if (parts.scheme not in ("ws", "wss") or not host or
                parts.username is not None or parts.password is not None or
                parts.query or parts.fragment or parts.path not in ("", "/", "/agent") or
                (port is not None and not 1 <= port <= 65535) or
                any(char.isspace() for char in destination)):
            raise ValueError()
        # These are routing aliases, not inferred default activity hosts.
        relay = {("war", 18081): "yc.xyzw.rest", ("payload", 18082): "pt.xyzw.rest"}
        if host in ("localhost", "127.0.0.1"):
            host = relay[(entry.spec.service, port)]
            result["url"] = "ws://" + host + "/agent"
        else:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None
            if address is not None and not address.is_global:
                raise ValueError()
            result["url"] = urlunsplit((parts.scheme, parts.netloc, "/agent", "", ""))
    except (ValueError, KeyError):
        raise GameError("endpoint") from None
    return result


async def read_war_snapshot(client, entry):
    _require_field(entry)
    if entry.spec.snapshot_command is None:
        raise GameError("activity_snapshot_not_readonly")
    body = await client.request(entry.spec.snapshot_command,
                                {"battlefieldId": entry.battlefield_id})
    if not isinstance(body, dict) or not isinstance(body.get("battlefield"), dict):
        raise GameError("activity_shape")
    field = body["battlefield"]
    if (body.get("battlefieldId") != entry.battlefield_id or
            field.get("id") != entry.battlefield_id or
            not all(isinstance(field.get(k), dict) for k in ("roles", "buildingData", "marches"))):
        raise GameError("activity_shape")
    return body


def peach_enter_summary(command, body, *, battlefield_id, self_role_id):
    """Parse an already-observed *own* enter response, sending no command.

    Later Payload notifications contain partial bf data.  Other actors also
    produce enter broadcasts, so neither is accepted as a fresh full map.
    This is an offline parser for future supervised integration, not an
    implementation of a live Payload subscription or automation.
    """
    if (command != "payload_enterbfresp" or not isinstance(body, dict) or
            type(self_role_id) is not int or self_role_id <= 0 or
            body.get("roleId") != self_role_id or body.get("bfId") != battlefield_id):
        raise GameError("activity_shape")
    field = body.get("bf")
    if (not isinstance(field, dict) or field.get("id") != battlefield_id or
            not all(isinstance(field.get(k), dict) for k in ("roles", "legions", "carMap"))):
        raise GameError("activity_shape")
    me = field["roles"].get(str(self_role_id), field["roles"].get(self_role_id))
    if not isinstance(me, dict) or me.get("roleId") != self_role_id:
        raise GameError("activity_shape")
    tiles = body.get("tileDataMap")
    if not isinstance(tiles, dict) or not isinstance(tiles.get("tileData"), dict):
        raise GameError("activity_shape")
    position, march = _peach_location(field, tiles["tileData"], self_role_id)
    return {"battlefieldId": battlefield_id, "state": field.get("state"),
            "mapId": field.get("mapId"), "openTime": field.get("openTime"),
            "endTime": field.get("endTime"), "roleCount": len(field["roles"]),
            "legionCount": len(field["legions"]), "carCount": len(field["carMap"]),
            "self": {key: copy.deepcopy(me.get(key))
                     for key in ("roleId", "name", "state", "legionId", "energy")}
                    | {"position": position, "march": march}}


def _peach_location(field, tiles, role_id):
    # GDPayloadBfRole does not own an authoritative position.  As in
    # LPBattleField.getRolePos, tile membership wins over active car position.
    locations, car_locations, marches = [], [], []
    for tile_id, tile in tiles.items():
        if not isinstance(tile, dict):
            raise GameError("activity_shape")
        members, movements = tile.get("memberMap", {}), tile.get("marches", {})
        if not isinstance(members, dict) or not isinstance(movements, dict):
            raise GameError("activity_shape")
        if str(role_id) in members or role_id in members:
            match = re.fullmatch(r"(-?\d{1,5})_(-?\d{1,5})", str(tile_id))
            if match is None:
                raise GameError("activity_shape")
            locations.append({"x": int(match[1]), "y": int(match[2]), "source": "tile"})
        marches.extend(m for m in movements.values()
                       if isinstance(m, dict) and m.get("codeId") == role_id)
    for car in field["carMap"].values():
        if not isinstance(car, dict) or car.get("state") == "end":
            continue
        members = car.get("memberMap", {})
        if not isinstance(members, dict):
            raise GameError("activity_shape")
        if str(role_id) in members or role_id in members:
            point = car.get("position")
            if (not isinstance(point, dict) or
                    not all(type(point.get(k)) is int for k in ("x", "y"))):
                raise GameError("activity_shape")
            car_locations.append({"x": point["x"], "y": point["y"],
                                  "source": "car", "carId": car.get("id")})
    if len(locations) > 1 or len(car_locations) > 1 or len(marches) > 1:
        raise GameError("activity_shape")
    position = (locations or car_locations or [None])[0]
    march = {key: copy.deepcopy(marches[0].get(key))
             for key in ("id", "from", "to", "startTime", "endTime", "carId", "path")} if marches else None
    return position, march
