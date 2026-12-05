"""Four-provider integration fixtures, with local HTTP and fake game clients.

No fixture in this file performs an external login, DNS lookup or real game
connection. The real app, SessionHub, Runner and temporary encrypted Store are
exercised behind fake login/role-probe dependencies.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp.test_utils import TestClient, TestServer

from app import make_app
from dianfeng_login import CLIENT_VERSION as DF_VERSION, DianfengClient
from dream_session import CLIENT_VERSION as DREAM_VERSION, DreamClient
from game_client import GameClient, GameError
from jobs import Runner
from session_hub import SessionHub
from storage import ACCOUNT_METADATA_PREFIX, Store
from task_catalog import task_capabilities


GAMES = {"cs": "创世", "wushuang": "无双", "dream": "梦想", "dianfeng": "巅峰"}
PASSWORD = "offline-form-password-never-persist"


def credentials(provider, *, token=None, auth=True):
    host = "game.xyzw.rest" if provider == "cs" else provider + "-fixture.example"
    base = "http://" + host
    version = DF_VERSION if provider == "dianfeng" else DREAM_VERSION if provider == "dream" else "2.50.3-native"
    result = {"sessionProvider": provider, "url": base.replace("http:", "ws:") + "/agent",
              "roleToken": token or (provider + "-offline-role-token"),
              "version": version, "clientVersion": version,
              "encoding": "lx" if provider == "wushuang" else "x",
              "signing": provider in ("dream", "dianfeng"),
              "connVer": 0, "frameSize": 0, "extras": {"lang": "chinese"},
              "serverId": 101, "deviceId": "f" * 32}
    if provider != "cs":
        result["baseUrl"] = base
    if provider == "wushuang":
        result.update(zoneId=5, zoneName="离线无双区")
    elif provider == "dream":
        result.update(regionId=9, regionName="离线梦想区")
    elif provider == "dianfeng":
        result.update(authBase="http://103.192.208.136:29999", regionName="离线巅峰区",
                      expectedRoleId=33)
        if auth:
            result["authDefaultServerId"] = 101
    if auth:
        if provider == "cs":
            result["auth"] = {"gameId": "offline-game-id"}
        elif provider == "wushuang":
            result["auth"] = {"captcha_token": "", "time": 1, "uniqueId": "offline-user", "sign": "offline-sign"}
        else:
            result["auth"] = {"account": "offline-user", "authTicket": provider + "-offline-ticket",
                              "serverId": 101, "serverUrl": base, "ip": host, "port": "80", "region": "离线一区"}
    return result


class OfflineLogin:
    def __init__(self, provider):
        self.provider = provider
        self.login_calls = []
        self.login_kwargs = []
        self.refresh_calls = []
        self.discover_calls = 0
        self.reply_override = None

    async def discover(self):
        self.discover_calls += 1
        return {"clientVersion": DF_VERSION, "accepted": True, "regions": [], "automaticRegion": True}

    async def login(self, *args, **kwargs):
        self.login_calls.append(args)
        self.login_kwargs.append(kwargs)
        if self.reply_override is not None:
            return deepcopy(self.reply_override)
        return credentials(self.provider, token=self.provider + "-rotated-token-" + str(len(self.login_calls)))

    async def refresh(self, data):
        self.refresh_calls.append(deepcopy(data))
        return {**data, "roleToken": self.provider + "-refreshed-offline-token"}


class OfflineRoleClient:
    def __init__(self, data, sink, mode):
        self.credentials = deepcopy(data)
        self.sink = sink
        self.mode = mode

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def request(self, command, params=None):
        if command != "role_getroleinfo":
            raise AssertionError("only a read-only role query may reach the fake game client")
        self.sink.append((deepcopy(self.credentials), command, deepcopy(params)))
        if self.mode() == "rejected":
            raise GameError("authentication")
        if self.mode() == "bad-role":
            return {"role": {"roleId": 0}}
        return {"role": {"roleId": self.credentials.get("expectedRoleId", 33),
                         "serverId": 999 if self.mode() == "wrong-server" else self.credentials.get("serverId", 101),
                         "name": "离线真实响应形状", "level": 8}}


class NoScheduleRunner(Runner):
    async def scheduler(self):
        await asyncio.Event().wait()


class HubProviderIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def make_hub(self):
        self.adapters = {provider: OfflineLogin(provider) for provider in GAMES}
        return SessionHub(cs_login=self.adapters["cs"], wushuang_login=self.adapters["wushuang"],
                          dream_login=self.adapters["dream"], dianfeng_login=self.adapters["dianfeng"])

    async def test_client_profiles_and_role_parameters_remain_provider_specific(self):
        hub = self.make_hub()
        for provider in GAMES:
            with self.subTest(provider=provider):
                prepared, _ = hub.prepare_session(credentials(provider), provider)
                client = hub.client(prepared)
                expected = DianfengClient if provider == "dianfeng" else DreamClient if provider == "dream" else GameClient
                self.assertIs(type(client), expected)
                self.assertEqual(client.credentials["sessionProvider"], provider)
                self.assertIs(client.credentials["signing"], provider in ("dream", "dianfeng"))
                self.assertEqual(client.credentials["encoding"], "lx" if provider == "wushuang" else "x")
                self.assertEqual(hub.role_params(prepared)["platformExt"], "h5" if provider == "wushuang" else "mix")
                self.assertEqual(hub.role_params(prepared)["clientVersion"], credentials(provider)["clientVersion"])
        self.assertEqual(hub.client(credentials("dianfeng")).allowed_commands, frozenset({"role_getroleinfo"}))

    async def test_dianfeng_dedicated_asset_and_redeem_factories_keep_provider_identity(self):
        hub = self.make_hub()
        data, _ = hub.prepare_session(credentials("dianfeng"), "dianfeng")
        for name in ("redeem_client", "assets_client", "round_rewards_client"):
            with self.subTest(factory=name):
                client=getattr(hub,name)(data)
                self.assertEqual(client.credentials['sessionProvider'],'dianfeng')
                self.assertIs(client.credentials['signing'],True)
                self.assertIsNone(client.ws)
        self.assertTrue(all(not adapter.login_calls and not adapter.refresh_calls for adapter in self.adapters.values()))

    async def test_refresh_dispatch_retains_each_provider_signature_and_role_profile(self):
        hub = self.make_hub()
        for provider in GAMES:
            with self.subTest(provider=provider):
                data, _ = hub.prepare_session(credentials(provider), provider)
                result = await hub.refresh(data)
                self.assertEqual(result["sessionProvider"], provider)
                self.assertEqual(result["roleToken"], provider + "-refreshed-offline-token")
                self.assertIs(result["signing"], provider in ("dream", "dianfeng"))
                self.assertEqual(result["roleParams"], hub.role_params(data))
                self.assertEqual(len(self.adapters[provider].refresh_calls), 1)
        self.assertEqual([len(adapter.refresh_calls) for adapter in self.adapters.values()], [1, 1, 1, 1])

    async def test_explicit_cross_provider_sessions_fail_before_refresh(self):
        hub = self.make_hub()
        for source in GAMES:
            for selected in GAMES:
                if source == selected:
                    continue
                with self.subTest(source=source, selected=selected):
                    with self.assertRaises((ValueError, GameError)):
                        hub.prepare_session(credentials(source), selected)
        self.assertTrue(all(not adapter.refresh_calls for adapter in self.adapters.values()))

    async def test_dianfeng_refresh_cannot_change_provider_or_turn_off_signing(self):
        hub = self.make_hub()
        data, _ = hub.prepare_session(credentials("dianfeng"), "dianfeng")
        for change in ({"sessionProvider": "dream"}, {"signing": False}, {"encoding": "lx"}, {"roleToken": ""}):
            async def bad_refresh(current, change=change):
                return {**current, **change}
            self.adapters["dianfeng"].refresh = bad_refresh
            with self.subTest(change=change), self.assertRaises(GameError):
                await hub.refresh(data)

    async def test_imported_dianfeng_token_does_not_refresh_or_visit_another_login(self):
        hub = self.make_hub()
        data, _ = hub.prepare_session(credentials("dianfeng", auth=False), "dianfeng")
        self.assertEqual(await hub.refresh(data), data)
        self.assertTrue(all(not adapter.login_calls and not adapter.refresh_calls for adapter in self.adapters.values()))

    async def test_selected_merged_slot_keeps_original_auth_default_through_hub_refresh(self):
        hub = self.make_hub()
        data = credentials("dianfeng")
        data.update(serverId=26501, expectedRoleId=70000101, authDefaultServerId=1026501)
        data["auth"]["serverId"] = 1026501
        normalized, _ = hub.prepare_session(data, "dianfeng")
        client = hub.client(normalized)
        self.assertIs(type(client), DianfengClient)
        refreshed = await hub.refresh(normalized)
        for result in (normalized, client.credentials, refreshed):
            self.assertEqual(result["serverId"], 26501)
            self.assertEqual(result["expectedRoleId"], 70000101)
            self.assertEqual(result["authDefaultServerId"], 1026501)
            self.assertEqual(result["auth"]["serverId"], 1026501)
            self.assertTrue(result["signing"])
        with self.assertRaises(GameError):
            hub.prepare_session({**data, "authDefaultServerId": 26501}, "dianfeng")
        data.pop("expectedRoleId")
        with self.assertRaises(GameError):
            hub.prepare_session(data, "dianfeng")


class AppDianfengIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapters = {provider: OfflineLogin(provider) for provider in GAMES}
        self.probes = []
        self.probe_mode = "normal"

        def factory(data):
            return OfflineRoleClient(data, self.probes, lambda: self.probe_mode)

        self.hub = SessionHub(cs_login=self.adapters["cs"], wushuang_login=self.adapters["wushuang"],
                              dream_login=self.adapters["dream"], dianfeng_login=self.adapters["dianfeng"],
                              game_client_factory=factory, dream_client_factory=factory, dianfeng_client_factory=factory)
        work = Path(__file__).resolve().parents[1] / "work"
        work.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="dianfeng-integration-", dir=work)
        self.store = Store(self.temp.name)
        self.hosts = set()
        self.app = make_app(self.temp.name, {"127.0.0.1"}, self.hosts, store=self.store,
                            runner_factory=NoScheduleRunner, session_hub=self.hub)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hosts.add(self.client.server.host + ":" + str(self.client.server.port))

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self, provider="dianfeng", **fields):
        payload = {"label": "登录时备注", "group": "登录时分组", "username": "offline-user", "password": PASSWORD}
        if provider == "wushuang":
            payload["zoneId"] = 5
        elif provider == "dream":
            payload["regionId"] = 9
        elif provider == "cs":
            payload.update(ticket="offline-captcha-ticket", captcha="offline-captcha")
        payload.update(fields)
        endpoint = "chuangshi" if provider == "cs" else provider
        return await self.client.post("/api/login/" + endpoint, json=payload)

    async def registered_id(self, provider="dianfeng"):
        response = await self.login(provider)
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        return body["id"]

    async def test_normal_login_persists_only_after_the_read_only_role_probe(self):
        response = await self.login(serverId="101")
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(set(body), {"id", "job_id"})
        self.assertEqual(self.adapters["dianfeng"].login_calls, [("offline-user", PASSWORD, "101")])
        account = self.store.account(body["id"])
        self.assertEqual(account["game"], "巅峰")
        self.assertEqual(account["state"], "verified")
        self.assertEqual(account["summary"]["sessionProvider"], "dianfeng")
        self.assertEqual(account["summary"]["roleId"], "33")
        self.assertEqual(account["credentials"]["auth"]["account"], "offline-user")
        self.assertTrue(account["credentials"]["signing"])
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.probes[0][2], self.hub.role_params(account["credentials"]))
        self.assertNotIn(PASSWORD, json.dumps(account))
        for path in ("/api/state", "/api/health"):
            result = await self.client.get(path)
            text = await result.text()
            for secret in (PASSWORD, account["credentials"]["roleToken"], account["credentials"]["auth"]["authTicket"]):
                self.assertNotIn(secret, text)

    async def test_relogin_rotates_token_but_preserves_id_edited_metadata_and_history(self):
        account_id = await self.registered_id()
        original = self.store.account(account_id)
        response = await self.client.patch("/api/accounts/" + account_id,
                                           json={"label": "盐场二队03", "group": "自定义小号组"})
        self.assertEqual(response.status, 200, await response.json())
        self.store.set_setting("offline-history:" + account_id, {"must": "keep"})
        old_jobs = self.store.rows("SELECT * FROM jobs")
        old_items = self.store.rows("SELECT * FROM items")
        response = await self.login(label="不得覆盖编辑备注", group="不得覆盖编辑分组")
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        self.assertEqual(result["id"], account_id)
        self.assertEqual(len(self.store.accounts()), 1)
        current = self.store.account(account_id)
        self.assertEqual((current["label"], current["group_name"]), ("盐场二队03", "自定义小号组"))
        self.assertNotEqual(current["credentials"]["roleToken"], original["credentials"]["roleToken"])
        self.assertEqual(current["fingerprint"], original["fingerprint"])
        self.assertTrue(self.store.setting(ACCOUNT_METADATA_PREFIX + account_id))
        self.assertEqual(self.store.setting("offline-history:" + account_id), {"must": "keep"})
        self.assertTrue(all(row in self.store.rows("SELECT * FROM jobs") for row in old_jobs))
        self.assertTrue(all(row in self.store.rows("SELECT * FROM items") for row in old_items))

    async def test_failed_or_wrong_server_role_probe_never_registers_an_account(self):
        for mode in ("rejected", "bad-role", "wrong-server"):
            self.probe_mode = mode
            with self.subTest(mode=mode):
                response = await self.login()
                self.assertEqual(response.status, 400, await response.text())
                self.assertEqual(self.store.accounts(), [])
                self.assertEqual(self.store.rows("SELECT * FROM jobs"), [])

    async def test_other_three_login_routes_keep_their_providers_and_signatures(self):
        for provider in GAMES:
            with self.subTest(provider=provider):
                account_id = await self.registered_id(provider)
                account = self.store.account(account_id)
                self.assertEqual(account["game"], GAMES[provider])
                self.assertEqual(account["summary"]["sessionProvider"], provider)
                data, command, params = self.probes[-1]
                self.assertEqual(command, "role_getroleinfo")
                self.assertIs(data["signing"], provider in ("dream", "dianfeng"))
                self.assertEqual(params["platformExt"], "h5" if provider == "wushuang" else "mix")
                self.assertEqual(len(self.adapters[provider].login_calls), 1)
        self.assertEqual(len({row["id"] for row in self.store.accounts()}), 4)

    async def test_merged_target_registers_its_real_role_and_remains_separate_from_default(self):
        selected = credentials("dianfeng", token="offline-selected-main-token")
        selected.update(serverId=26501, authDefaultServerId=1026501, expectedRoleId=70000101)
        selected["auth"]["serverId"] = 1026501
        self.adapters["dianfeng"].reply_override = selected
        response = await self.login(serverId="26501")
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        target_id = result["id"]
        target = self.store.account(target_id)
        self.assertEqual(target["summary"]["roleId"], "70000101")
        self.assertEqual(target["summary"]["serverId"], 26501)
        self.assertEqual(target["credentials"]["auth"]["serverId"], 1026501)
        self.assertEqual(target["credentials"]["expectedRoleId"], 70000101)
        default = deepcopy(selected)
        default.update(serverId=1026501, expectedRoleId=70000102, roleToken="offline-default-slot-token")
        self.adapters["dianfeng"].reply_override = default
        default_id = await self.registered_id()
        self.assertNotEqual(default_id, target_id)
        self.adapters["dianfeng"].reply_override = {**selected, "roleToken": "offline-selected-main-token-rotated"}
        again = await self.login(serverId="26501")
        self.assertEqual((await again.json())["id"], target_id)
        self.assertEqual(len(self.store.accounts()), 2)

    async def test_public_discovery_is_automatic_and_does_not_login_or_probe(self):
        response = await self.client.get("/api/login/regions?provider=dianfeng")
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        self.assertEqual(result, {"provider": "dianfeng", "regions": [], "automaticRegion": True,
                                  "clientVersion": DF_VERSION, "accepted": True})
        self.assertEqual(self.adapters["dianfeng"].discover_calls, 1)
        self.assertFalse(self.probes)
        self.assertTrue(all(not adapter.login_calls for adapter in self.adapters.values()))

    async def test_state_and_feature_catalog_expose_dianfeng_adapted_tasks(self):
        await self.registered_id()
        response = await self.client.get("/api/state")
        state = await response.json()
        caps = state["capabilities"]["providers"]
        self.assertEqual(set(caps), set(GAMES))
        self.assertEqual(caps["dianfeng"], {"game": "巅峰", "login": True, "registration": True, "growth_read": True,"growth_run": True,"probe": True,
            "daily":True,"daily_rewards_read":True,"daily_rewards":True,"daily_workflow":True,"items_read":True,"items_use":True,
            "weekly_read":True,"weekly_run":True,"weekly_fill":True,
            "assets_read":True,"round_rewards_read":True,"round_rewards_claim":True,"redeem_codes":True,
            "salt_probe":True,"salt_follow":True,"salt":True})
        for provider in ("cs", "wushuang", "dream"):
            for action in ("daily", "daily_rewards", "daily_workflow", "weekly_read", "weekly_run", "redeem_codes", "assets_read"):
                self.assertIs(caps[provider][action], True)
        adapted=['growth_read','growth_run','probe','daily','daily_rewards_read','daily_rewards','daily_workflow','assets_read','items_read','items_use','weekly_read','weekly_run','weekly_fill','round_rewards_read','round_rewards_claim','redeem_codes','salt_probe','salt_follow']
        self.assertEqual([row["action"] for row in task_capabilities("dianfeng")],adapted)
        self.assertTrue(all("dianfeng" not in row["providers"] for row in state["tasks"] if row["action"] not in adapted))
        self.assertEqual(len(state['dailyWorkflows']),1)
        response = await self.client.get("/api/features")
        features = (await response.json())["features"]
        connection = next(row for row in features if row["id"] == "dianfeng_connection")
        self.assertEqual(connection["provider_status"], {"dianfeng": "live"})
        self.assertEqual(connection["available_providers"], ["dianfeng"])
        self.assertIn("已有真实账号登录与刷新验证", connection["description"])
        self.assertIn("已开放盐场", connection["description"])
        registration = next(row for row in features if row["id"] == "game_account_registration")
        self.assertEqual(registration["available_providers"], ["dream", "dianfeng"])
        self.assertTrue(all("dianfeng" not in row["available_providers"] for row in features
                            if row not in (connection, registration) and row['group']!='salt' and row['id'] not in ('daily_today','account_task_queue','dianfeng_daily_items','dianfeng_welfare_weekly','dianfeng_round_rewards','dianfeng_redeem','dianfeng_assets','growth_modules','assets_refine_auto','assets_pet_refining','assets_fish_actions','assets_pearl_refining')))

    async def test_role_list_endpoint_returns_choices_without_entering_or_saving_role(self):
        calls = []
        async def discover_roles(username, password):
            calls.append((username, password))
            return {"roles": [{"roleId": 801, "serverId": 201, "name": "fixture-main", "isDefault": False}],
                    "defaultServerId": 301, "clientVersion": DF_VERSION}
        self.adapters["dianfeng"].discover_roles = discover_roles
        payload = {"username": "offline-user", "password": PASSWORD}
        response = await self.client.post('/api/login/dianfeng/roles?provider=dianfeng', json=payload)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())["roles"][0]["roleId"], 801)
        self.assertEqual(calls, [("offline-user", PASSWORD)])
        self.assertEqual(self.probes, [])
        self.assertEqual(self.store.accounts(), [])
        self.assertEqual(self.adapters["dianfeng"].login_calls, [])
        bad = await self.client.post('/api/login/dianfeng/roles?provider=cs', json=payload)
        self.assertEqual(bad.status, 400)
        bad = await self.client.post('/api/login/dianfeng/roles?provider=dianfeng', json={**payload,"authTicket":"forbidden"})
        self.assertEqual(bad.status, 400)
        self.assertEqual(len(calls), 1)

    async def test_selected_role_id_reaches_dianfeng_adapter_as_explicit_selector(self):
        response = await self.login(roleId=801, serverId=201)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.adapters["dianfeng"].login_kwargs[-1], {"role_id": 801})
        self.assertEqual(self.adapters["dianfeng"].login_calls[-1][-1], 201)

    async def test_unadapted_task_endpoints_reject_dianfeng_before_queue_creation(self):
        account_id = await self.registered_id()
        original_jobs = self.store.rows("SELECT * FROM jobs")
        original_items = self.store.rows("SELECT * FROM items")
        original_probes = len(self.probes)
        for action in [row["action"] for row in task_capabilities() if 'dianfeng' not in row['providers']]:
            for endpoint, payload in (("/api/jobs", {"action": action, "accounts": [account_id]}),
                                      ("/api/tasks", {"kind": action, "accountIds": [account_id]})):
                with self.subTest(action=action, endpoint=endpoint):
                    response = await self.client.post(endpoint, json=payload)
                    self.assertEqual(response.status, 400, await response.text())
                    self.assertEqual(self.store.rows("SELECT * FROM jobs"), original_jobs)
                    self.assertEqual(self.store.rows("SELECT * FROM items"), original_items)
        self.assertEqual(len(self.probes), original_probes)

    async def test_probe_queue_refreshes_only_dianfeng_and_keeps_signed_role_read(self):
        account_id = await self.registered_id()
        response = await self.client.post("/api/tasks", json={"kind": "probe", "accountIds": [account_id]})
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        task = self.app["runner"].tasks[result["id"]]
        await asyncio.wait_for(task, 5)
        job = self.store.rows("SELECT state FROM jobs WHERE id=?", (result["id"],))[0]
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(self.adapters["dianfeng"].refresh_calls), 1)
        self.assertTrue(all(not self.adapters[provider].refresh_calls for provider in ("cs", "wushuang", "dream")))
        data, command, params = self.probes[-1]
        self.assertEqual(data["sessionProvider"], "dianfeng")
        self.assertIs(data["signing"], True)
        self.assertEqual(command, "role_getroleinfo")
        self.assertEqual(params["clientVersion"], DF_VERSION)

    async def test_cross_provider_login_reply_cannot_register_under_dianfeng(self):
        self.adapters["dianfeng"].reply_override = credentials("dream")
        response = await self.login()
        self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.store.accounts(), [])
        self.assertFalse(self.probes)


if __name__ == "__main__":
    unittest.main()
