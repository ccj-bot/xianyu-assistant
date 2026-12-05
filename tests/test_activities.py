"""Offline contract tests. Synthetic bodies are not live activity evidence."""
import copy
from pathlib import Path
import unittest

from activities import (ActivityReadClient, READ_ONLY_COMMANDS, activity_credentials,
                        parse_entry, peach_enter_summary, read_entry,
                        read_peach_tasks, read_war_snapshot)
from game_client import GameError


def entry(activity="peach", **info):
    defaults = {"bfId": "peach-test", "phase": "test-only", "sid": "payload:test",
                "domainName": "ws://127.0.0.1:18082"}
    if activity in ("salt", "flag"):
        defaults = {"battlefieldId": "war-test", "type": 6 if activity == "flag" else 15,
                    "legionWarMapType": 2 if activity == "flag" else 12,
                    "sid": "war:test", "domainName": "ws://127.0.0.1:18081"}
    return parse_entry(activity, {"info": {**defaults, **info}})


def own_peach_enter():
    return {"bfId": "peach-test", "roleId": 100,
            "bf": {"id": "peach-test", "state": "started", "mapId": 1,
                   "openTime": 1000, "endTime": 2000,
                   "roles": {"100": {"roleId": 100, "name": "测试小号", "state": "idle",
                                      "legionId": 10, "energy": 100}},
                   "legions": {"10": {}}, "carMap": {"8": {"id": 8}}},
            "tileDataMap": {"tileData": {"1_2": {"memberMap": {"100": 1}, "marches": {}}}}}


class Recorder:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def request(self, command, params):
        self.calls.append((command, params))
        return copy.deepcopy(self.response)


class ActivityTest(unittest.TestCase):
    def test_native_routing_reuses_token_and_does_not_change_main_credentials(self):
        credentials = {"url": "ws://game.xyzw.rest/agent", "roleToken": "fake-test-token",
                       "encoding": "x", "connVer": 0,
                       "extras": {"lang": "chinese", "sid2": "old-field"}}
        old = copy.deepcopy(credentials)
        routed = activity_credentials(credentials, entry())
        self.assertEqual(routed["url"], "ws://pt.xyzw.rest/agent")
        self.assertEqual(routed["extras"]["sid2"], "payload:test")
        self.assertEqual(routed["roleToken"], credentials["roleToken"])
        self.assertEqual(activity_credentials(credentials, entry("flag"))["url"],
                         "ws://yc.xyzw.rest/agent")
        self.assertEqual(credentials, old)

    def test_no_sid_uses_main_connection_despite_domain_name(self):
        credentials = {"url": "ws://game.xyzw.rest/agent", "extras": {"sid2": "stale"}}
        routed = activity_credentials(credentials, entry(sid=""))
        self.assertEqual(routed["url"], credentials["url"])
        self.assertNotIn("sid2", routed["extras"])

    def test_only_exact_verified_loopback_relays_and_clean_destinations(self):
        bad = ("ws://127.0.0.1:18081",  # other service's relay
               "ws://127.0.0.1:18882/agent", "ws://100.64.0.10/agent",
               "ws://169.254.169.254/agent", "ws://[::1]/agent",
               "ws://example.com/agent?token=must-not-forward",
               "ws://example.com/agent#fragment", "ws://user:secret@example.com/agent",
               "ws://example.com/arbitrary", "https://example.com",
               "ws://example.com:99999/agent", "ws://example.com /agent")
        for destination in bad:
            with self.subTest(destination=destination), self.assertRaises(GameError):
                activity_credentials({"extras": {}}, entry(domainName=destination))
        self.assertEqual(activity_credentials({"extras": {}}, entry(
            domainName="wss://example.com:443/"))["url"], "wss://example.com:443/agent")

    def test_empty_entry_is_inactive_without_inventing_a_field_or_schedule(self):
        result = parse_entry("peach", {})
        self.assertEqual(result.battlefield_id, "")
        self.assertIsNone(result.summary()["startTime"])
        self.assertIsNone(result.summary()["ended"])
        self.assertFalse(result.summary()["hasBattlefield"])
        with self.assertRaises(GameError):
            activity_credentials({"extras": {}}, result)

    def test_passive_parser_does_not_accept_deltas_or_other_actor_enter_broadcasts(self):
        body = own_peach_enter()
        result = peach_enter_summary("payload_enterbfresp", body,
                                    battlefield_id="peach-test", self_role_id=100)
        self.assertEqual(result["self"]["name"], "测试小号")
        self.assertEqual(result["self"]["position"], {"x": 1, "y": 2, "source": "tile"})
        self.assertEqual(result["carCount"], 1)
        with self.assertRaises(GameError):
            peach_enter_summary("payload_startmarchresp", body,
                                battlefield_id="peach-test", self_role_id=100)
        with self.assertRaises(GameError):
            peach_enter_summary("payload_enterbfresp", body,
                                battlefield_id="peach-test", self_role_id=200)
        del body["bf"]["carMap"]
        with self.assertRaises(GameError):
            peach_enter_summary("payload_enterbfresp", body,
                                battlefield_id="peach-test", self_role_id=100)

    def test_payload_locations_come_from_tile_membership_or_active_car_not_role_position(self):
        body = own_peach_enter()
        body["bf"]["roles"]["100"]["position"] = {"x": 999, "y": 999}
        body["bf"]["carMap"]["8"] = {"id": 8, "state": "normal",
            "memberMap": {"100": 1}, "position": {"x": 5, "y": 6}}
        result = peach_enter_summary("payload_enterbfresp", body,
                                    battlefield_id="peach-test", self_role_id=100)
        self.assertEqual(result["self"]["position"]["source"], "tile")
        body["tileDataMap"]["tileData"] = {}
        result = peach_enter_summary("payload_enterbfresp", body,
                                    battlefield_id="peach-test", self_role_id=100)
        self.assertEqual(result["self"]["position"], {"x": 5, "y": 6, "source": "car", "carId": 8})

    def test_used_protocol_and_mode_constants_exist_in_extracted_target_client(self):
        source = Path(__file__).resolve().parents[1] / "work/target_static/modules"
        if not (source / "data-index.txt").is_file():
            self.skipTest("Decoded client is a local research fixture, not a server dependency")
        data = (source / "data-index.txt").read_text(encoding="utf-8")
        for command in READ_ONLY_COMMANDS:
            self.assertIn('= "' + command + '"', data)
        self.assertIn('Qe[Qe.flag = 6] = "flag"', data)
        configs = (source / "Configs.txt").read_text(encoding="utf-8")
        self.assertIn('n[n.FLAG_MAP = 2] = "FLAG_MAP"', configs)
        payload = (source / "LegionPayloadModule.txt").read_text(encoding="utf-8")
        self.assertIn("LegionService.getPayloadBf({})", payload)
        self.assertIn("PayloadService.getTeamInfo({\nbfId: t,\nroleId: e", payload)


class ActivityAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_scope_blocks_all_mutations_before_any_socket_access(self):
        client = ActivityReadClient({})
        for command in ("legion_signin", "mail_claimallattachment", "payload_enterbf",
                        "payload_setbattleteam", "payload_useitem", "payload_useskill",
                        "war_startmarch", "war_speedup", "war_resurrect", "moon_start"):
            with self.subTest(command=command), self.assertRaises(GameError) as caught:
                await client.request(command, {})
            self.assertEqual(caught.exception.kind, "unsupported")
        with self.assertRaises(GameError):
            await client.request("war_getbattlefieldinfo", {})  # main scope only

    async def test_flag_does_not_assume_the_current_salt_field_is_a_flag_match(self):
        client = Recorder({"info": {"battlefieldId": "war-test", "type": 15,
                                    "legionWarMapType": 12}})
        current = await read_entry(client, "flag")
        self.assertFalse(current.matches_requested_mode)
        with self.assertRaises(GameError) as caught:
            await read_war_snapshot(client, current)
        self.assertEqual(caught.exception.kind, "activity_mode")
        self.assertEqual(client.calls, [("legion_getbattlefield", {})])
        self.assertTrue(entry("flag").matches_requested_mode)

    async def test_peach_has_no_synthetic_read_only_map_query(self):
        client = Recorder({})
        with self.assertRaises(GameError) as caught:
            await read_war_snapshot(client, entry())
        self.assertEqual(caught.exception.kind, "activity_snapshot_not_readonly")
        self.assertEqual(client.calls, [])

    async def test_peach_tasks_keep_progress_and_never_claim_rewards(self):
        task = {"phase": "1023", "selfPoint": 10, "legionPoint": 20,
                "taskMap": {"7": {"typ": 7, "progress": 3, "claimedProgress": 1}},
                "progressMap": {"1": 5}}
        client = Recorder({"payloadTask": task, "firstLegionId": 10})
        result = await read_peach_tasks(client)
        self.assertEqual(result["taskMap"]["7"]["claimedProgress"], 1)
        self.assertEqual(result["firstLegionId"], 10)
        self.assertEqual(client.calls, [("legion_getpayloadtask", {})])

    async def test_war_snapshot_rejects_mismatched_fields_without_trying_another_id(self):
        client = Recorder({"battlefieldId": "another", "battlefield": {
            "id": "another", "roles": {}, "buildingData": {}, "marches": {}}})
        with self.assertRaises(GameError):
            await read_war_snapshot(client, entry("flag"))
        self.assertEqual(client.calls, [("war_getbattlefieldinfo", {"battlefieldId": "war-test"})])


if __name__ == "__main__":
    unittest.main()
