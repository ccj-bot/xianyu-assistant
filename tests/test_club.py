"""Own-club identity and cache contracts, using synthetic offline responses."""
import copy
from pathlib import Path
import unittest

from club import ClubClient, parse_roster, validate_target
from game_client import GameError


def response():
    return {"info": {"id": 10, "name": "测试俱乐部", "members": {
        "100": {"roleId": 100, "name": "小号", "job": 999, "online": 0},
        "200": {"roleId": 200, "name": "副团长同名", "job": 2, "online": 0},
        "201": {"roleId": 201, "name": "副团长同名", "job": 999, "online": 1900000000},
        "300": {"roleId": 300, "name": "团长", "job": 1, "online": -1}}}}


def roster():
    return parse_roster(response(), account_id="account-A", own_role_id="100",
                        legion_id="10", fetched_at=1000)


def select(value, role_id="200", **kwargs):
    params = {"account_id": "account-A", "own_role_id": "100", "legion_id": "10", "now": 1100}
    params.update(kwargs)
    return validate_target(value, role_id, **params)


class ClubTest(unittest.TestCase):
    def test_real_shape_and_role_ids_are_normalized_without_name_lookup(self):
        value = roster()
        self.assertEqual(value["accountId"], "account-A")
        self.assertEqual(value["legionId"], "10")
        self.assertEqual(value["ownRoleId"], "100")
        self.assertEqual(value["fetchedAt"], 1000.0)
        self.assertEqual(select(value)["job"], 2)
        other = select(value, "201")
        self.assertEqual(other["name"], "副团长同名")
        self.assertEqual(other["roleId"], "201")
        with self.assertRaises(GameError):
            select(value, "副团长同名")

    def test_online_zero_is_true_positive_timestamp_and_minus_one_are_false(self):
        members = {item["roleId"]: item for item in roster()["members"]}
        self.assertIs(members["200"]["online"], True)
        self.assertEqual(members["200"]["onlineAt"], 0)
        self.assertIs(members["201"]["online"], False)
        self.assertEqual(members["201"]["onlineAt"], 1900000000)
        self.assertIs(members["300"]["online"], False)
        self.assertEqual(members["300"]["onlineAt"], -1)

    def test_missing_online_is_not_guessed_as_online(self):
        body = response()
        del body["info"]["members"]["200"]["online"]
        value = parse_roster(body, account_id="account-A", own_role_id=100,
                             legion_id=10, fetched_at=1000)
        member = select(value, "200")
        self.assertIsNone(member["online"])
        self.assertIsNone(member["onlineAt"])

    def test_live_shape_requesting_member_can_omit_online_without_losing_roster(self):
        # Regression from the real read-only yc12 probe: the requesting
        # member had roleId/name/job but did not have an online field.
        for null_value in (False, True):
            body = response()
            del body["info"]["members"]["100"]["online"]
            if null_value:
                body["info"]["members"]["100"]["online"] = None
            with self.subTest(explicit_null=null_value):
                value = parse_roster(body, account_id="account-A", own_role_id=100,
                                     legion_id=10, fetched_at=1000)
                me = next(m for m in value["members"] if m["roleId"] == "100")
                self.assertIsNone(me["online"])
                self.assertIsNone(me["onlineAt"])
                self.assertEqual(select(value)["roleId"], "200")

    def test_unknown_online_must_be_a_consistent_normalized_pair(self):
        for online, online_at in ((True, None), (False, None), (None, 0), (None, -1)):
            value = roster()
            value["members"][1]["online"] = online
            value["members"][1]["onlineAt"] = online_at
            with self.subTest(online=online, online_at=online_at), self.assertRaises(GameError):
                select(value)

    def test_only_info_members_are_used_and_foreign_club_shapes_are_not_accepted(self):
        body = response()
        body["list"] = [{"roleId": 999, "name": "其他团的人"}]
        value = parse_roster(body, account_id="account-A", own_role_id=100, legion_id=10,
                             fetched_at=1000)
        with self.assertRaises(GameError) as caught:
            select(value, "999")
        self.assertEqual(caught.exception.kind, "club_target")
        for foreign in ({"legion": body["info"]}, {"list": list(body["info"]["members"].values())}):
            with self.subTest(foreign=foreign), self.assertRaises(GameError):
                parse_roster(foreign, account_id="account-A", own_role_id=100, legion_id=10)

    def test_own_membership_and_expected_club_are_required(self):
        body = response()
        del body["info"]["members"]["100"]
        with self.assertRaises(GameError) as caught:
            parse_roster(body, account_id="account-A", own_role_id=100, legion_id=10)
        self.assertEqual(caught.exception.kind, "club_identity")
        with self.assertRaises(GameError):
            parse_roster(response(), account_id="account-A", own_role_id=100, legion_id=11)

    def test_deleted_unknown_or_no_club_is_not_a_savable_roster(self):
        for body, club_id in (({}, 10), ({"info": {"id": 0}}, 10),
                              ({"info": {**response()["info"], "isDeleted": True}}, 10),
                              (response(), 0), (response(), None)):
            with self.subTest(club_id=club_id), self.assertRaises(GameError) as caught:
                parse_roster(body, account_id="account-A", own_role_id=100, legion_id=club_id)
            self.assertEqual(caught.exception.kind, "club_absent")

    def test_members_map_key_must_match_record_and_duplicate_ids_are_rejected(self):
        body = response()
        body["info"]["members"]["200"]["roleId"] = 201
        with self.assertRaises(GameError):
            parse_roster(body, account_id="account-A", own_role_id=100, legion_id=10)
        value = roster()
        value["members"].append(copy.deepcopy(value["members"][1]))
        with self.assertRaises(GameError):
            select(value)

    def test_target_self_or_missing_id_is_rejected(self):
        value = roster()
        with self.assertRaises(GameError) as caught:
            select(value, "100")
        self.assertEqual(caught.exception.kind, "club_self")
        for target in ("999", "", None, True, 200.0, "0200", "200 "):
            with self.subTest(target=target), self.assertRaises(GameError):
                select(value, target)

    def test_cached_roster_cannot_cross_accounts_even_for_the_same_own_role_or_club(self):
        with self.assertRaises(GameError) as caught:
            select(roster(), account_id="account-B", max_age=None)
        self.assertEqual(caught.exception.kind, "club_identity")

    def test_other_own_role_and_changed_club_always_invalidate_cached_scope(self):
        for changed in ({"own_role_id": "201"}, {"legion_id": "11"}):
            with self.subTest(changed=changed), self.assertRaises(GameError) as caught:
                select(roster(), max_age=None, **changed)
            self.assertEqual(caught.exception.kind, "club_identity")

    def test_expired_list_blocks_new_save_but_existing_choice_accepts_fresh_list(self):
        old = roster()
        with self.assertRaises(GameError) as caught:
            select(old, now=1000 + 86401)
        self.assertEqual(caught.exception.kind, "club_stale")
        # Persisted selection is the stable roleId, not a new manual selection.
        saved_role_id = "200"
        body = response()
        body["info"]["members"][saved_role_id]["name"] = "目标改名了"
        fresh = parse_roster(body, account_id="account-A", own_role_id=100,
                             legion_id=10, fetched_at=1000 + 86401)
        self.assertEqual(select(fresh, saved_role_id, now=1000 + 86402)["name"], "目标改名了")
        self.assertEqual(select(old, now=1000 + 86401, max_age=None)["roleId"], saved_role_id)

    def test_target_leaves_club_and_new_roster_invalidates_old_choice(self):
        body = response()
        del body["info"]["members"]["200"]
        fresh = parse_roster(body, account_id="account-A", own_role_id=100,
                             legion_id=10, fetched_at=1100)
        with self.assertRaises(GameError) as caught:
            select(fresh, max_age=None)
        self.assertEqual(caught.exception.kind, "club_target")

    def test_timestamps_cannot_be_future_milliseconds_nan_or_boolean(self):
        for stamp in (float("nan"), float("inf"), True, "1000", 0):
            value = roster()
            value["fetchedAt"] = stamp
            with self.subTest(stamp=stamp), self.assertRaises(GameError):
                select(value)
        value = roster()
        value["fetchedAt"] = 1100000
        with self.assertRaises(GameError):
            select(value, max_age=None)

    def test_normalized_cache_fields_are_checked_and_selection_does_not_mutate_cache(self):
        value = roster()
        selected = select(value)
        selected["name"] = "caller changed copy"
        self.assertEqual(select(value)["name"], "副团长同名")
        value["members"][1]["online"] = False
        with self.assertRaises(GameError):
            select(value)

    def test_large_role_ids_remain_exact_strings(self):
        body = response()
        rid = "90071992547409931"
        member = body["info"]["members"].pop("200")
        member["roleId"] = int(rid)
        body["info"]["members"][int(rid)] = member
        value = parse_roster(body, account_id="account-A", own_role_id=100,
                             legion_id=10, fetched_at=1000)
        self.assertEqual(select(value, rid)["roleId"], rid)

    def test_source_schema_and_online_semantics_match_target_client(self):
        source = Path(__file__).resolve().parents[1] / "work/target_static/modules"
        if not (source / "data-index.txt").is_file():
            self.skipTest("Static client fixtures are not a deployed server dependency")
        data = (source / "data-index.txt").read_text(encoding="utf8")
        self.assertIn('Rfe.Legion_GetInfo = "legion_getinfo"', data)
        self.assertIn('return e.info = new Zu(), e.firstMonthDate', data)
        self.assertIn('e.signInTime = 0, e.online = 0, e.joinTime', data)
        view = (source / "LegionDataView.txt").read_text(encoding="utf8")
        self.assertIn('return 0 === this.online;', view)
        self.assertIn('m.prototype, "members"', view)


class ClubAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_client_does_not_inherit_any_daily_or_club_write_commands(self):
        client = ClubClient({})
        self.assertEqual(client.allowed_commands, {"role_getroleinfo", "legion_getinfo"})
        for command in ("legion_signin", "mail_claimallattachment", "legion_leave",
                        "legion_kickout", "legion_changejob", "legion_getinfobyid",
                        "war_startmarch", "war_resurrect"):
            with self.subTest(command=command), self.assertRaises(GameError) as caught:
                await client.request(command, {})
            self.assertEqual(caught.exception.kind, "unsupported")


if __name__ == "__main__":
    unittest.main()
