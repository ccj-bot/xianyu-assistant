"""Local contract fixtures for the independent Dianfeng login adapter."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import socket
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dianfeng_login import (
    CLIENT_VERSION,
    DianfengClient,
    DianfengLogin,
    normalize_dianfeng_session,
    parse_existing_roles,
    role_params,
    select_existing_role,
)
from game_client import GameError
from protocol import decode, encode, wire_decode, wire_encode


class FixtureResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "127.0.0.1", "port": port,
                 "family": socket.AF_INET, "proto": socket.IPPROTO_TCP, "flags": 0}]

    async def close(self):
        pass


class DianfengContractTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.mode = "normal"
        self.default_server_id = 101
        self.role_rows = {"101": {"roleId": 33, "serverId": 101, "name": "fixture-role"}}
        self.authuser_params = []
        app = web.Application()
        app.router.add_get("/player-auth/api/client-version", self.client_version)
        app.router.add_post("/player-auth/api/login", self.login)
        app.router.add_post("/login/serverlist", self.roles)
        app.router.add_post("/login/authuser", self.authuser)
        app.router.add_get("/agent", self.agent)
        app.router.add_post("/forbidden", self.forbidden)
        self.server = TestServer(app)
        await self.server.start_server()
        self.port = self.server.port
        self.auth_base = f"http://player-fixture.example:{self.port}"
        self.game_base = f"http://game-fixture.example:{self.port}"
        self.adapter = DianfengLogin(
            auth_base=self.auth_base,
            connector_factory=lambda: aiohttp.TCPConnector(resolver=FixtureResolver()),
        )

    async def asyncTearDown(self):
        await self.server.close()

    async def client_version(self, request):
        self.calls.append("client-version")
        self.assertEqual(request.query["clientVersion"], CLIENT_VERSION)
        return web.json_response({"accepted": self.mode != "outdated", "required": True, "message": ""})

    async def login(self, request):
        self.calls.append("login")
        body = await request.json()
        self.assertEqual(body, {
            "username": "fixture-user",
            "password": "fixture password",
            "clientVersion": CLIENT_VERSION,
        })
        if self.mode == "rejected":
            return web.json_response({"success": False, "message": "do-not-retain-server-detail"})
        if self.mode == "redirect":
            raise web.HTTPFound(location=self.auth_base + "/forbidden")
        return web.json_response({
            "success": True,
            "authTicket": "fixture-auth-ticket",
            "serverId": self.default_server_id,
            "areaId": 7,
            "serverName": "巅峰测试服",
            "region": "一区",
            "ip": "game-fixture.example",
            "port": self.port,
            "serverUrl": self.game_base if self.mode != "private" else "http://127.0.0.1",
        })

    async def forbidden(self, request):
        self.calls.append("forbidden")
        raise AssertionError("credential request redirect must not be followed")

    async def roles(self, request):
        self.calls.append("roles")
        params = wire_decode(await request.read())
        self.assertEqual(params["platform"], "hortor")
        self.assertEqual(params["platformExt"], "mix")
        self.assertEqual(params["oriPlatform"], "")
        self.assertEqual(params["areaId"], 0)
        self.assertEqual(json.loads(params["info"])["authTicket"], "fixture-auth-ticket")
        self.assertEqual(json.loads(params["info"])["serverId"], self.default_server_id)
        roles = {} if self.mode == "no-role" else deepcopy(self.role_rows)
        if self.mode == "empty-role":
            roles = {"101": {"roleId": 0, "serverId": 101}}
        return web.Response(body=wire_encode({"cmd": "login_serverlistresp", "code": 0, "body": {"roles": roles}}, "lx"))

    async def authuser(self, request):
        self.calls.append("authuser")
        self.assertEqual(request.headers["O4e-Encoding"], "lx")
        params = wire_decode(await request.read())
        self.assertEqual(params["platform"], "hortor")
        self.assertEqual(params["oriPlatform"], "")
        self.assertEqual(params["platformExt"], "mix")
        self.authuser_params.append(deepcopy(params))
        self.assertIn(str(params["serverId"]), self.role_rows, "authuser cannot create a missing slot")
        self.assertEqual(params["scene"], 0)
        self.assertEqual(params["referrerInfo"], "")
        self.assertEqual(len(params["deviceUniqueId"]), 32)
        self.assertEqual(json.loads(params["info"]), {
            "account": "fixture-user",
            "authTicket": "fixture-auth-ticket",
            "serverId": self.default_server_id,
            "serverUrl": self.game_base,
            "region": "一区",
            "ip": "game-fixture.example",
            "port": str(self.port),
        })
        selected = self.role_rows[str(params["serverId"])]
        return web.Response(body=wire_encode({
            "cmd": "login_authuserresp",
            "code": 0,
            "body": {"roleToken": "fixture-role-token", "roleId": selected["roleId"] if self.mode != "auth-wrong-role" else selected["roleId"] + 1,
                     "serverUrl": self.game_base if self.mode != "changed" else "https://other.example",
                     "serverId": params["serverId"]},
        }, "lx"))

    async def agent(self, request):
        self.calls.append("agent")
        self.assertEqual(set(request.query), {"p", "e", "perMessageDeflate", "lang"})
        self.assertEqual(request.query["e"], "x")
        self.assertEqual(request.query["lang"], "chinese")
        connection = json.loads(request.query["p"])
        self.assertEqual(set(connection), {"roleToken", "sessId", "connId", "isRestore"})
        self.assertEqual(connection["roleToken"], "fixture-role-token")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        message = await ws.receive(timeout=5)
        self.assertEqual(message.type, aiohttp.WSMsgType.BINARY)
        outer = wire_decode(message.data)
        self.assertEqual(outer["cmd"], "role_getroleinfo")
        params = decode(outer["body"])
        self.assertEqual(params, role_params())
        # Independent reproduction of the statically read client sign formula.
        body_md5 = hashlib.md5(outer["body"]).hexdigest()
        signed = f"fixture-role-token|role_getroleinfo|{outer['seq']}|{outer['time']}|{body_md5}|xianyu-ws-packet-sign-v1"
        self.assertEqual(outer["sign"], hashlib.md5(signed.encode()).hexdigest())
        selected = self.role_rows[str(self.authuser_params[-1]["serverId"])]
        role_id = selected["roleId"] + 1 if self.mode == "ws-wrong-role" else selected["roleId"]
        server_id = selected["serverId"] + 1 if self.mode == "ws-wrong-server" else selected["serverId"]
        await ws.send_bytes(wire_encode({"cmd": "role_getroleinforesp", "resp": outer["seq"], "seq": 1,
              "code": 0, "body": encode({"role": {"roleId": role_id, "serverId": server_id, "name": "fixture-role"}})}, "x"))
        await ws.receive()
        return ws

    async def test_discovery_has_no_fake_region_list(self):
        result = await self.adapter.discover()
        self.assertTrue(result["accepted"])
        self.assertEqual(result["regions"], [])
        self.assertEqual(result["regionMode"], "login_response")
        self.assertEqual(self.calls, ["client-version"])

    async def test_normal_login_and_lx_authuser_drop_password(self):
        credentials = await self.adapter.login("fixture-user", "fixture password")
        self.assertEqual(self.calls, ["client-version", "login", "roles", "authuser"])
        self.assertEqual(credentials["sessionProvider"], "dianfeng")
        self.assertEqual(credentials["encoding"], "x")
        self.assertTrue(credentials["signing"])
        self.assertEqual(credentials["serverId"], 101)
        self.assertEqual(credentials["authDefaultServerId"], 101)
        self.assertEqual(credentials["expectedRoleId"], 33)
        self.assertEqual(credentials["roleToken"], "fixture-role-token")
        serialized = json.dumps(credentials, ensure_ascii=False)
        self.assertNotIn("fixture password", serialized)
        self.assertEqual(credentials["roleParams"], role_params(credentials))
        self.calls.clear()
        refreshed = await self.adapter.refresh(credentials)
        self.assertEqual(self.calls, ["client-version", "roles", "authuser"])
        self.assertEqual(refreshed["auth"], credentials["auth"])
        self.assertNotIn("fixture password", json.dumps(refreshed))

    async def test_local_signed_role_probe_omits_connect_version(self):
        credentials = await self.adapter.login("fixture-user", "fixture password")
        async with DianfengClient(credentials, connector=aiohttp.TCPConnector(resolver=FixtureResolver())) as client:
            result = await client.request("role_getroleinfo", role_params(credentials))
            self.assertEqual(result["role"]["roleId"], 33)
            for command in ("mail_claimallattachment", "legion_signin", "discount_giftcode", "legionwar_getinfo"):
                with self.assertRaises(GameError) as ctx:
                    await client.request(command, {})
                self.assertEqual(ctx.exception.kind, "unsupported")

    async def test_no_existing_role_never_reaches_authuser(self):
        for mode in ("no-role", "empty-role"):
            with self.subTest(mode=mode):
                self.calls.clear()
                self.mode = mode
                with self.assertRaises(GameError) as ctx:
                    await self.adapter.login("fixture-user", "fixture password")
                self.assertEqual(ctx.exception.kind, "existing_role_required")
                self.assertNotIn("authuser", self.calls)

    async def test_rejection_redirect_private_route_and_changed_token_route_fail_closed(self):
        for mode in ("rejected", "redirect", "private", "changed", "outdated"):
            with self.subTest(mode=mode):
                self.calls.clear()
                self.mode = mode
                with self.assertRaises(GameError) as ctx:
                    await self.adapter.login("fixture-user", "fixture password")
                self.assertNotIn("fixture password", str(ctx.exception))
                self.assertNotIn("do-not-retain-server-detail", str(ctx.exception))
                self.assertNotIn("forbidden", self.calls)
                if mode != "changed":
                    self.assertNotIn("authuser", self.calls)

    async def test_bad_role_params_blocked_before_connect(self):
        client = DianfengClient({})
        with self.assertRaises(GameError):
            await client.request("role_getroleinfo", {"platformExt": "h5"})

    async def test_missing_server_key_is_rejected_without_creating_a_role(self):
        with self.assertRaises(GameError) as ctx:
            await self.adapter.login("fixture-user", "fixture password", server_id=999)
        self.assertEqual(ctx.exception.kind, "existing_role_required")
        self.assertNotIn("authuser", self.calls)

    def use_merged_roles(self):
        self.default_server_id = 1026501
        self.role_rows = {
            "26501": {"serverId": 26501, "roleId": 70000101, "name": "fixture-main", "level": 12,
                      "hiddenAuthData": "MUST-NOT-BE-RETURNED"},
            "1026501": {"serverId": 1026501, "roleId": 70000102, "name": "fixture-default"},
            "2026501": {"serverId": 2026501, "roleId": 70000103, "name": "fixture-secondary"},
        }

    async def test_merged_slots_support_exact_server_or_unique_role_without_rewriting_info(self):
        self.use_merged_roles()
        for selectors, expected_server in (({}, 1026501), ({"server_id": 26501}, 26501),
                ({"role_id": "70000101"}, 26501), ({"server_id": "2026501"}, 2026501),
                ({"server_id": 26501, "role_id": 70000101}, 26501)):
            with self.subTest(selectors=selectors):
                data = await self.adapter.login("fixture-user", "fixture password", **selectors)
                self.assertEqual(data["serverId"], expected_server)
                self.assertEqual(data["expectedRoleId"], self.role_rows[str(expected_server)]["roleId"])
                self.assertEqual(data["authDefaultServerId"], 1026501)
                self.assertEqual(data["auth"]["serverId"], 1026501)
                if expected_server != 1026501:
                    self.assertEqual(data['regionName'],f'角色服 {expected_server}')
                    self.assertEqual(data['serverName'],'')
                self.assertEqual(self.authuser_params[-1]["serverId"], expected_server)
                self.assertEqual(json.loads(self.authuser_params[-1]["info"]), data["auth"])

    async def test_role_discovery_never_calls_authuser_or_returns_authentication_material(self):
        self.use_merged_roles()
        result = await self.adapter.discover_roles("fixture-user", "fixture password")
        self.assertEqual(self.calls, ["client-version", "login", "roles"])
        self.assertEqual(result["defaultServerId"], 1026501)
        self.assertEqual({row["serverId"] for row in result["roles"]}, {26501, 1026501, 2026501})
        self.assertEqual([row["serverId"] for row in result["roles"] if row["isDefault"]], [1026501])
        self.assertTrue(all(set(row) <= {"serverId", "roleId", "name", "level", "isDefault"} for row in result["roles"]))
        text = json.dumps(result)
        for secret in ("fixture-auth-ticket", "fixture-role-token", "fixture password", "MUST-NOT-BE-RETURNED"):
            self.assertNotIn(secret, text)

    async def test_role_id_is_never_reinterpreted_as_server_key_and_conflicting_selectors_stop(self):
        self.use_merged_roles()
        for selectors, kind in (({"server_id": 70000101}, "existing_role_required"),
                ({"server_id": 26501, "role_id": 70000102}, "server_mismatch"),
                ({"role_id": 999}, "existing_role_required")):
            self.calls.clear()
            with self.subTest(selectors=selectors), self.assertRaises(GameError) as ctx:
                await self.adapter.login("fixture-user", "fixture password", **selectors)
            self.assertEqual(ctx.exception.kind, kind)
            self.assertNotIn("authuser", self.calls)

    async def test_ambiguous_role_id_and_missing_default_never_guess_a_role(self):
        self.use_merged_roles()
        self.role_rows["2026501"]["roleId"] = 70000101
        with self.assertRaises(GameError) as ctx:
            await self.adapter.login("fixture-user", "fixture password", role_id=70000101)
        self.assertEqual(ctx.exception.kind, "server_selection")
        self.assertNotIn("authuser", self.calls)
        del self.role_rows["1026501"]
        with self.assertRaises(GameError) as ctx:
            await self.adapter.login("fixture-user", "fixture password")
        self.assertEqual(ctx.exception.kind, "existing_role_required")
        self.assertNotIn("authuser", self.calls)

    async def test_refresh_preserves_the_selected_slot_and_stops_on_role_replacement(self):
        self.use_merged_roles()
        data = await self.adapter.login("fixture-user", "fixture password", role_id=70000101)
        refreshed = await self.adapter.refresh(data)
        for key in ("serverId", "expectedRoleId", "authDefaultServerId", "auth"):
            self.assertEqual(refreshed[key], data[key])
        self.role_rows["26501"]["roleId"] = 123456
        self.calls.clear()
        with self.assertRaises(GameError):
            await self.adapter.refresh(data)
        self.assertEqual(self.calls, ["client-version", "roles"])

    async def test_wrong_authuser_role_and_wrong_ws_role_or_server_are_rejected(self):
        self.use_merged_roles()
        self.mode = "auth-wrong-role"
        with self.assertRaises(GameError) as ctx:
            await self.adapter.login("fixture-user", "fixture password", role_id=70000101)
        self.assertEqual(ctx.exception.kind, "role_shape")
        self.mode = "normal"
        data = await self.adapter.login("fixture-user", "fixture password", server_id=26501)
        for mode in ("normal", "ws-wrong-role", "ws-wrong-server"):
            self.mode = mode
            async with DianfengClient(data, connector=aiohttp.TCPConnector(resolver=FixtureResolver())) as client:
                if mode == "normal":
                    result = await client.request("role_getroleinfo")
                    self.assertEqual(result["role"]["roleId"], 70000101)
                else:
                    with self.assertRaises(GameError) as ctx:
                        await client.request("role_getroleinfo")
                    self.assertEqual(ctx.exception.kind, "role_shape")

    async def test_legacy_unbound_refresh_requires_normal_relogin(self):
        data = await self.adapter.login("fixture-user", "fixture password")
        data.pop("expectedRoleId")
        self.calls.clear()
        with self.assertRaises(GameError) as ctx:
            await self.adapter.refresh(data)
        self.assertEqual(ctx.exception.kind, "role_shape")
        self.assertEqual(self.calls, [])

    async def test_normalizer_sanitizes_auth_and_refresh_rejects_mismatched_route(self):
        credentials = await self.adapter.login("fixture-user", "fixture password")
        sanitized, _ = normalize_dianfeng_session({
            **credentials, "password": "must-drop-outer",
            "auth": {**credentials["auth"], "password": "must-drop-inner"}})
        self.assertNotIn("must-drop", json.dumps(sanitized))
        self.assertEqual(sanitized["auth"], credentials["auth"])
        self.calls.clear()
        with self.assertRaises(GameError):
            await self.adapter.refresh({**credentials, "baseUrl": "https://other.example"})
        self.assertEqual(self.calls, [])
        with self.assertRaises(GameError):
            await self.adapter.refresh({**credentials, "authBase": "https://other.example"})
        self.assertEqual(self.calls, [])

    async def test_client_rejects_unsigned_profile_before_any_network(self):
        credentials = await self.adapter.login("fixture-user", "fixture password")
        self.calls.clear()
        for change in ({"signing": False}, {"encoding": "lx"}, {"connVer": 3}, {"frameSize": 100}):
            with self.subTest(change=change):
                with self.assertRaises(GameError):
                    async with DianfengClient({**credentials, **change}):
                        pass
        self.assertEqual(self.calls, [])


class DianfengShapeTest(unittest.TestCase):
    def test_roles_map_conflicts_and_duplicate_canonical_server_keys_are_rejected(self):
        for roles in ({"101": {"roleId": 33, "serverId": 102}},
                {"101": {"roleId": 33, "serverId": 101}, "0101": {"roleId": 44, "serverId": 101}}):
            with self.subTest(roles=roles), self.assertRaises(GameError):
                parse_existing_roles({"body": {"roles": roles}})
        response = {"body": {"roles": {"101": {"serverId": 101, "roleId": 33},
                                          "1000101": {"serverId": 1000101, "roleId": 33}}}}
        with self.assertRaises(GameError):
            select_existing_role(response, 101, role_id=33)
        self.assertEqual(select_existing_role(response, 101, server_id=1000101, role_id=33)["serverId"], 1000101)

    def test_normalize_requires_x_session_and_only_role_query_is_supported(self):
        data = {
            "sessionProvider": "dianfeng",
            "url": "ws://game-fixture.example:28080/agent",
            "roleToken": "role-token",
            "version": CLIENT_VERSION,
            "encoding": "x",
            "connVer": 0,
            "frameSize": 0,
            "extras": {"lang": "chinese"},
            "signing": True,
            "clientVersion": CLIENT_VERSION,
        }
        credentials, fingerprint = normalize_dianfeng_session(data)
        self.assertEqual(credentials["sessionProvider"], "dianfeng")
        self.assertEqual(credentials["encoding"], "x")
        self.assertEqual(len(fingerprint), 64)
        self.assertEqual(DianfengClient.allowed_commands, frozenset({"role_getroleinfo"}))
        with self.assertRaises(GameError):
            normalize_dianfeng_session({**data, "encoding": "lx"})
        with self.assertRaises(GameError):
            normalize_dianfeng_session({**data, "signing": False})
        with self.assertRaises(GameError):
            normalize_dianfeng_session({**data, "url": "ws://127.0.0.1/agent"})
        with self.assertRaises(GameError):
            normalize_dianfeng_session({**data, "url": "ws://game-fixture.example/agent1"})

    def test_role_params_are_exact_and_no_writes_are_enabled(self):
        self.assertEqual(role_params(), {
            "platform": "hortor",
            "platformExt": "mix",
            "inviteUid": 0,
            "clientVersion": CLIENT_VERSION,
            "scene": "",
        })


if __name__ == "__main__":
    unittest.main()
