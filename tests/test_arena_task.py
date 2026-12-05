"""Offline arena workflow checks using native-shaped teams and receipts."""
import asyncio
from copy import deepcopy
import datetime as dt
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import arena_task
from game_client import GameError


ACCOUNT = 'offline-arena-account'
SUMMARY = {'roleId': '42', 'serverId': 1}
CREDENTIALS = {'sessionProvider': 'cs', 'serverId': 1,
               'version': '2.50.3-native'}
RUNTIME = {'battleVersion': 2050003, 'ticketItemId': 1007,
           'sourceVersion': 'fixture-v1', 'source': 'fixture-public'}
OPTIONS = {'targetRank': 10, 'maxBattles': 1, 'maxCandidates': 1}
READS = {'role_getroleinfo', 'arena_getarearank', 'team_getallteam',
         'role_gettargetteam', 'arena_getbattlerecord'}


def beijing_ms(hour):
    zone = dt.timezone(dt.timedelta(hours=8))
    return int(dt.datetime(2026, 10, 25, hour, tzinfo=zone).timestamp() * 1000)


def battle_team(role_id):
    return {'roleId': role_id, 'power': 100, 'team': {
        '0': {'id': 101, 'index': 0, 'level': 400, 'star': 8, 'order': 2,
              'skin': 0, 'attribute': {'1': 20, '2': 2 ** 60}, 'enchantMap': {}}},
        'weaponId': 0, 'petUId': '', 'petId': 0, 'lordSkinId': 0}


def role_team():
    return {'roleTeam': {'roleId': 42, 'battleTeamInfo': {'1': {
        '0': {'heroId': 101, 'level': 400, 'star': 8, 'order': 2,
              'useSkin': 0, 'attribute': {}}}}, 'powerInfo': {'1': 100},
        'updateTimeInfo': {'1': beijing_ms(12) // 1000},
        'weapon': {}, 'pet': {}, 'lordSkin': {}}}


def history_record(target=43, *, won=True, record_id=1, created=100, attack=True):
    return {'id': record_id, 'roleId': 42, 'oppositeId': target, 'isWin': won,
            'isAttack': attack, 'score': 10, 'created': created}


class FakeStore:
    def __init__(self):
        self.values = {}
        self.history = []

    def setting(self, key, default=None):
        return deepcopy(self.values.get(key, default))

    def set_setting(self, key, value):
        self.values[key] = deepcopy(value)
        self.history.append((key, deepcopy(value)))

    def log(self, *args):
        pass


class FakeRunner:
    def __init__(self, store=None):
        self.store = store or FakeStore()
        self.control_versions = {}
        self.hub = SimpleNamespace(provider=lambda value: value['sessionProvider'])
        self.items = []

    async def checkpoint(self, *_):
        pass

    def item(self, *args, **kwargs):
        self.items.append((args, kwargs))


class FakeClient:
    """An explicit command allowlist fails if the workflow adds an unaudited call."""
    def __init__(self, *, wins=6, tickets=11, hour=12, rank=100,
                 mismatch=False, changed_role=False, uncertain=False,
                 sparring_cost=0, uncertain_command='fight_startpvp', omit_expire_items=False,
                 targets=(43,), disabled_targets=(), history=()):
        self.server_time_ms = beijing_ms(hour)
        self.calls = []
        self.wins = wins
        self.tickets = tickets
        self.rank = rank
        self.score = 100
        self.sparrings = 0
        self.formals = 0
        self.mismatch = mismatch
        self.changed_role = changed_role
        self.uncertain = uncertain
        self.uncertain_command = uncertain_command
        self.sparring_cost = sparring_cost
        self.omit_expire_items = omit_expire_items
        self.store = None
        self.targets = targets
        self.disabled_targets = disabled_targets
        self.current_target = 43
        self.history = history

    def count(self, command):
        return sum(name == command for name, _ in self.calls)

    def writes(self):
        return [(name, params) for name, params in self.calls if name not in READS]

    def combat(self, won):
        body = {'battleData': {'leftTeam': battle_team(42),
                              'rightTeam': battle_team(self.current_target),
                              'result': {'isWin': won, 'isTimeout': 0}}}
        if self.mismatch:
            body['battleData']['rightTeam']['team']['0']['level'] += 1
        return body

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command in ('fight_startpvp', 'fight_startareaarena'):
            attempt = self.store.setting('arenaAttempt:' + ACCOUNT)
            assert attempt and attempt['status'] == 'in_flight', \
                'the action intent must be durable before dispatch'
        if command == 'role_getroleinfo':
            own_id = 99 if self.changed_role and self.sparrings else 42
            role = {'roleId': own_id, 'serverId': 1,
                'items': {'1007': {'itemId': 1007, 'quantity': self.tickets, 'ext': {}}}}
            if not self.omit_expire_items:
                role['expireItems'] = {}
            return {'role': role}
        if command == 'arena_getarearank':
            return {'myRank': {'roleId': 42, 'serverId': 1, 'rank': self.rank, 'score': self.score}}
        if command == 'arena_getbattlerecord':
            return {'list': deepcopy(list(self.history))}
        if command == 'team_getallteam':
            return role_team()
        if command == 'role_gettargetteam':
            return {'teamInfo': battle_team(int(params['targetId'])),
                    'serverId': 1, 'cCMonsterId': 0}
        if command == 'arena_startarea':
            return {'areaArena': {'roleId': 42, 'phaseInfo': {'261019': {'phase': '261019'}}},
                    'isNewPhase': False}
        if command == 'arena_getareatarget':
            return {'roleList': [{'roleId': rid,
                    'info': {'name': 'fixture', 'power': 100}, 'score': 100} for rid in self.targets]}
        if command == 'fight_startpvp':
            self.current_target = params['targetId']
            if self.current_target in self.disabled_targets:
                raise GameError('rejected', 4100050)
            self.sparrings += 1
            if self.uncertain and self.uncertain_command == command:
                raise GameError('network')
            self.tickets -= self.sparring_cost
            return self.combat(self.sparrings <= self.wins)
        if command == 'fight_startareaarena':
            self.current_target = params['targetId']
            self.formals += 1
            if self.uncertain and self.uncertain_command == command:
                raise GameError('network')
            self.tickets -= 1
            self.rank = 5
            return self.combat(True)
        raise AssertionError('unexpected arena command: ' + command)


class ArenaTaskTest(unittest.IsolatedAsyncioTestCase):
    async def run_arena(self, runner, client, *, job='job', on_interval=None, options=None):
        client.store = runner.store
        with patch.object(arena_task, 'resolve_arena_runtime', AsyncMock(return_value=RUNTIME)), \
                patch.object(arena_task, 'wait_interval', AsyncMock(side_effect=on_interval)):
            result = await arena_task.run_arena(
                runner, job, ACCOUNT, client, CREDENTIALS, {}, SUMMARY, OPTIONS if options is None else options)
            self.assertIsInstance(result, dict)
            return result

    async def test_historical_win_can_challenge_a_target_with_sparring_disabled(self):
        runner = FakeRunner()
        client = FakeClient(disabled_targets=(43,), history=[history_record()])
        result = await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 0)
        self.assertEqual(client.formals, 1)
        self.assertEqual(result['selection']['source'], 'history')
        self.assertEqual(result['selection']['recordId'], '1')
        self.assertIsNone(result['sparring'])
        self.assertEqual(result['stopReason'], 'arena_target_reached')

    async def test_latest_loss_overrides_old_win_without_spending_a_ticket(self):
        runner = FakeRunner()
        client = FakeClient(history=[history_record(created=100),
            history_record(won=False, record_id=2, created=200)])
        result = await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 0)
        self.assertEqual(client.formals, 0)
        self.assertIn({'targetRoleId': '43', 'reason': 'history_loss'}, result['skippedCandidates'])

    async def test_known_defense_winner_is_prioritized_over_unseen_candidates(self):
        runner = FakeRunner()
        client = FakeClient(targets=(43, 44), history=[history_record(44, attack=False)])
        result = await self.run_arena(runner, client, options={'targetRank': 10})
        self.assertEqual(client.count('fight_startpvp'), 0)
        self.assertEqual([params['targetId'] for name, params in client.calls
                          if name == 'fight_startareaarena'], [44])
        self.assertIs(result['selection']['isAttack'], False)

    async def test_historical_winner_can_be_challenged_outside_current_random_list(self):
        runner = FakeRunner()
        client = FakeClient(targets=(43,), disabled_targets=(43,),
                            history=[history_record(44)])
        result = await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 0)
        self.assertEqual([params['targetId'] for name, params in client.calls
                          if name == 'fight_startareaarena'], [44])
        self.assertEqual(result['selection']['source'], 'history')
        self.assertEqual(result['stopReason'], 'arena_target_reached')

    async def test_definitively_rejected_history_target_does_not_stop_other_winners(self):
        runner=FakeRunner()
        client=FakeClient(targets=(43,44),history=[history_record(43),history_record(44,record_id=2)])
        request=client.request
        async def rejected_target(command,params):
            if command=='fight_startareaarena' and params['targetId']==43:
                raise GameError('rejected',200020)
            return await request(command,params)
        client.request=rejected_target
        result=await self.run_arena(runner,client,options={'targetRank':10})
        self.assertEqual(client.formals,1)
        self.assertEqual(result['selection']['targetRoleId'],'44')
        self.assertEqual(result['stopReason'],'arena_target_reached')

    async def test_bad_opponent_snapshot_does_not_stop_other_history_winners(self):
        runner=FakeRunner()
        client=FakeClient(targets=(43,44),history=[history_record(43),history_record(44,record_id=2)])
        request=client.request
        async def malformed_target(command,params):
            if command=='role_gettargetteam' and params['targetId']==43:
                return {'teamInfo':{}}
            return await request(command,params)
        client.request=malformed_target
        result=await self.run_arena(runner,client,options={'targetRank':10})
        self.assertEqual(client.formals,1)
        self.assertEqual(result['selection']['targetRoleId'],'44')
        self.assertEqual(result['stopReason'],'arena_target_reached')

    async def test_history_from_another_role_does_not_qualify_a_closed_target(self):
        runner = FakeRunner()
        row = history_record(); row['roleId'] = 99
        client = FakeClient(disabled_targets=(43,), history=[row])
        result = await self.run_arena(runner, client)
        self.assertEqual(result['historyStatus'], 'unknown')
        self.assertEqual(client.count('fight_startpvp'), 1)
        self.assertEqual(client.formals, 0)

    async def test_rejected_history_read_falls_back_to_normal_sparring(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        async def rejected_history(command, params):
            if command == 'arena_getbattlerecord':
                raise GameError('rejected', 123)
            return await request(command, params)
        client.request = rejected_history
        result = await self.run_arena(runner, client)
        self.assertEqual(result['historyStatus'], 'unknown')
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.formals, 1)

    async def test_winning_without_score_or_rank_progress_changes_target(self):
        runner = FakeRunner()
        client = FakeClient(tickets=50, history=[history_record()])
        request = client.request
        async def unchanged_rank(command, params):
            body = await request(command, params)
            if command == 'fight_startareaarena':
                client.rank = 100
            return body
        client.request = unchanged_rank
        result = await self.run_arena(runner, client, options={'targetRank': 10})
        self.assertEqual(client.formals, 1)
        self.assertEqual(result['stopReason'], 'arena_no_qualified_target')
        self.assertIn({'targetRoleId': '43', 'reason': 'no_progress'}, result['skippedCandidates'])

    async def test_score_gain_allows_repeating_winner_before_rank_improves(self):
        runner = FakeRunner()
        client = FakeClient(tickets=50, history=[history_record()])
        request = client.request
        async def score_based_ladder(command, params):
            body = await request(command, params)
            if command == 'fight_startareaarena':
                client.score += 10
                if client.formals == 1:
                    client.rank = 100
            return body
        client.request = score_based_ladder
        result = await self.run_arena(runner, client, options={'targetRank': 10})
        self.assertEqual(client.formals, 2)
        self.assertEqual(client.count('fight_startpvp'), 0)
        self.assertEqual(result['currentScore'], 120)
        self.assertEqual(result['stopReason'], 'arena_target_reached')

    async def test_verified_regular_stock_qualifies_without_expiring_inventory(self):
        runner, client = FakeRunner(), FakeClient(tickets=726, omit_expire_items=True)
        result = await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(result['ticketsRemaining'], 725)
        self.assertIs(result['ticketsExact'], False)

    async def test_regular_lower_bound_at_reserve_cannot_prove_sufficient_tickets(self):
        runner, client = FakeRunner(), FakeClient(tickets=10, omit_expire_items=True)
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'arena_tickets_unknown')
        self.assertEqual(result['ticketsRemaining'], 10)
        self.assertIs(result['ticketsExact'], False)
        self.assertEqual(client.writes(), [])

    async def test_reached_target_takes_precedence_over_incomplete_low_inventory(self):
        runner, client = FakeRunner(), FakeClient(tickets=11, omit_expire_items=True)
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(result['ticketsRemaining'], 10)
        self.assertIs(result['ticketsExact'], False)

    async def test_missing_regular_or_invalid_expiry_still_stops_without_writes(self):
        for mode in ('missing_regular', 'invalid_expiry'):
            with self.subTest(mode=mode):
                runner, client = FakeRunner(), FakeClient(tickets=726, omit_expire_items=True)
                original = client.request
                async def request(command, params):
                    reply = await original(command, params)
                    if command == 'role_getroleinfo':
                        if mode == 'missing_regular':
                            reply['role'].pop('items')
                        else:
                            reply['role']['expireItems'] = 'invalid'
                    return reply
                client.request = request
                result = await self.run_arena(runner, client)
                self.assertEqual(result['stopReason'], 'arena_tickets_unknown')
                self.assertIsNone(result['ticketsRemaining'])
                self.assertEqual(client.writes(), [])

    async def test_six_of_ten_wins_allows_one_formal_and_checks_actual_rank(self):
        runner, client = FakeRunner(), FakeClient(wins=6)
        await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        formal_index = next(i for i, (name, _) in enumerate(client.calls)
                            if name == 'fight_startareaarena')
        self.assertTrue(any(name == 'arena_getarearank'
                            for name, _ in client.calls[formal_index + 1:]))
        self.assertEqual(client.rank, 5)
        self.assertGreaterEqual(client.count('role_getroleinfo'), 12)
        for name, params in client.calls:
            if name in ('fight_startpvp', 'fight_startareaarena'):
                self.assertEqual(params, {'targetId': 43, 'battleVersion': 2050003})
            if name == 'arena_getareatarget':
                self.assertEqual(params, {'refresh': False})

    async def test_native_buffs_random_enchants_and_sparse_losses_allow_full_qualification(self):
        runner, client = FakeRunner(), FakeClient(wins=6)
        request = client.request
        async def native_battle(command, params):
            body = await request(command, params)
            if command in ('fight_startpvp', 'fight_startareaarena'):
                for side in ('leftTeam', 'rightTeam'):
                    fighter = body['battleData'][side]['team']['0']
                    fighter['attribute'] = {'5': 0.13, '7': 0.13}
                    fighter['enchantMap'] = {'59': client.sparrings + 0.5}
                if body['battleData']['result']['isWin'] is False:
                    del body['battleData']['result']['isWin']
            return body
        client.request = native_battle
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertEqual(result['sparring']['wins'], 6)

    async def test_five_of_ten_wins_never_sends_formal_fight(self):
        runner, client = FakeRunner(), FakeClient(wins=5)
        await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 0)

    async def test_preflight_limits_do_not_match_or_fight(self):
        for settings in ({'tickets': 10}, {'hour': 22}, {'rank': 10}):
            with self.subTest(settings=settings):
                runner, client = FakeRunner(), FakeClient(**settings)
                await self.run_arena(runner, client)
                self.assertEqual(client.writes(), [])

    async def test_changed_lineup_or_identity_prevents_formal_fight(self):
        for settings in ({'mismatch': True}, {'changed_role': True}):
            with self.subTest(settings=settings):
                runner, client = FakeRunner(), FakeClient(**settings)
                await self.run_arena(runner, client)
                self.assertEqual(client.count('fight_startpvp'), 1)
                self.assertEqual(client.count('fight_startareaarena'), 0)

    async def test_sparring_ticket_decrease_stops_before_another_write(self):
        runner, client = FakeRunner(), FakeClient(tickets=20, sparring_cost=1)
        await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 1)
        self.assertEqual(client.count('fight_startareaarena'), 0)
        writes = client.writes()
        await self.run_arena(runner, client, job='unexpected-charge-retry')
        self.assertEqual(client.writes(), writes)

    async def test_uncertain_free_spar_can_start_ten_fresh_trials_on_next_run(self):
        runner, client = FakeRunner(), FakeClient(uncertain=True)
        await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 1)
        attempt = runner.store.setting('arenaAttempt:' + ACCOUNT)
        self.assertEqual(attempt['status'], 'uncertain')
        client.uncertain = False
        client.sparrings = 0
        await self.run_arena(runner, client, job='next-job')
        self.assertEqual(client.count('fight_startpvp'), 11)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertNotEqual(runner.store.setting('arenaAttempt:' + ACCOUNT)['id'], attempt['id'])

    async def test_uncertain_formal_fight_is_never_replayed(self):
        runner = FakeRunner()
        client = FakeClient(uncertain=True, uncertain_command='fight_startareaarena')
        await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        attempt = runner.store.setting('arenaAttempt:' + ACCOUNT)
        self.assertEqual(attempt['status'], 'uncertain')
        writes_before = client.writes()
        await self.run_arena(runner, client, job='formal-retry')
        self.assertEqual(client.writes(), writes_before)
        self.assertEqual(runner.store.setting('arenaAttempt:' + ACCOUNT), attempt)

    async def test_restart_marks_inflight_attempt_interrupted_and_holds_it(self):
        runner, client = FakeRunner(), FakeClient(uncertain=True, uncertain_command='fight_startareaarena')
        await self.run_arena(runner, client)
        attempt = runner.store.setting('arenaAttempt:' + ACCOUNT)
        attempt['status'] = 'in_flight'
        runner.store.set_setting('arenaAttempt:' + ACCOUNT, attempt)
        arena_task.mark_arena_interrupted(runner.store, ACCOUNT)
        recovered = runner.store.setting('arenaAttempt:' + ACCOUNT)
        self.assertEqual(recovered['status'], 'interrupted')
        writes_before = client.writes()
        await self.run_arena(runner, client, job='after-restart')
        self.assertEqual(client.writes(), writes_before)
        self.assertEqual(runner.store.setting('arenaAttempt:' + ACCOUNT), recovered)

    async def test_restart_between_confirmed_requests_clears_stale_running_view(self):
        runner, client = FakeRunner(), FakeClient()
        entry = {'id': 'confirmed-request', 'status': 'confirmed'}
        runner.store.set_setting('arenaAttempt:' + ACCOUNT, entry)
        runner.store.set_setting('arenaRun:' + ACCOUNT, {
            'state': 'running', 'phase': 'sparring', 'sparring': {'trials': 10, 'qualified': True}})
        arena_task.mark_arena_interrupted(runner.store, ACCOUNT)
        view = runner.store.setting('arenaRun:' + ACCOUNT)
        self.assertEqual(view['state'], 'interrupted')
        self.assertEqual(view['stopReason'], 'arena_restarted')
        self.assertIsNone(view['sparring']['qualified'])
        self.assertEqual(runner.store.setting('arenaAttempt:' + ACCOUNT), entry)
        await self.run_arena(runner, client, job='restart-new-batch')
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)

    async def test_limits_changing_after_tenth_spar_prevent_formal_fight(self):
        changes = (
            ('server_time_ms', beijing_ms(22), 'arena_outside_hours'),
            ('tickets', 10, 'arena_ticket_reserve'),
            ('rank', 10, 'arena_target_reached'),
        )
        for field, value, reason in changes:
            with self.subTest(field=field):
                runner, client = FakeRunner(), FakeClient()

                async def change_after_tenth():
                    if client.sparrings == 10:
                        setattr(client, field, value)

                result = await self.run_arena(runner, client, on_interval=change_after_tenth)
                self.assertEqual(client.count('fight_startpvp'), 10)
                self.assertEqual(client.count('fight_startareaarena'), 0)
                self.assertEqual(result['stopReason'], reason)
                if field == 'rank':
                    self.assertEqual(result['state'], 'done')

    async def test_pause_resume_revision_discards_spars_and_stops_writes(self):
        runner, client = FakeRunner(), FakeClient()
        writes_at_resume = None

        async def pause_then_resume():
            nonlocal writes_at_resume
            if client.sparrings == 6:
                # A completed pause/resume still invalidates the old observation.
                runner.control_versions['job'] = 2
                writes_at_resume = client.writes()

        result = await self.run_arena(runner, client, on_interval=pause_then_resume)
        self.assertEqual(result['stopReason'], 'arena_controls_changed')
        self.assertEqual(client.count('fight_startpvp'), 6)
        self.assertEqual(client.count('fight_startareaarena'), 0)
        self.assertEqual(client.writes(), writes_at_resume)
        # A later run must collect ten new results instead of reusing six wins.
        fresh_client = FakeClient()
        await self.run_arena(runner, fresh_client, job='after-resume')
        self.assertEqual(fresh_client.count('fight_startpvp'), 10)
        self.assertEqual(fresh_client.count('fight_startareaarena'), 1)

    async def test_cancelling_free_spar_preserves_record_but_next_run_collects_fresh_trials(self):
        runner, client = FakeRunner(), FakeClient()
        dispatched = asyncio.Event()
        release = asyncio.Event()
        request = client.request

        async def delayed_receipt(command, params):
            body = await request(command, params)
            if command == 'fight_startpvp':
                dispatched.set()
                await release.wait()
            return body

        client.request = delayed_receipt
        task = asyncio.create_task(self.run_arena(runner, client))
        try:
            await asyncio.wait_for(dispatched.wait(), 1)
            pending = runner.store.setting('arenaAttempt:' + ACCOUNT)
            self.assertEqual(pending['status'], 'in_flight')
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        preserved = runner.store.setting('arenaAttempt:' + ACCOUNT)
        self.assertEqual(preserved['id'], pending['id'])
        self.assertIn(preserved['status'], ('uncertain', 'interrupted'))
        self.assertEqual(runner.store.setting('arenaRun:' + ACCOUNT)['state'], 'stopped')
        client.request = request
        client.sparrings = 0
        await self.run_arena(runner, client, job='after-cancel')
        self.assertEqual(client.count('fight_startpvp'), 11)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertNotEqual(runner.store.setting('arenaAttempt:' + ACCOUNT)['id'], preserved['id'])

    async def test_qualified_candidate_is_challenged_without_rematching_random_list(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request

        async def disappeared_candidate(command, params):
            body = await request(command, params)
            if command == 'arena_getareatarget' and client.sparrings == 10:
                return {'roleList': []}
            return body

        client.request = disappeared_candidate
        result = await self.run_arena(runner, client)
        self.assertEqual(client.count('fight_startpvp'), 10)
        self.assertEqual(client.count('arena_getareatarget'), 1)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertEqual(result['stopReason'], 'arena_target_reached')

    async def test_disabled_opponent_is_skipped_before_next_full_qualification(self):
        runner = FakeRunner()
        client = FakeClient(targets=(43, 44), disabled_targets=(43,))
        result = await self.run_arena(runner, client, options={'targetRank': 10})
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        spars = [params['targetId'] for name, params in client.calls if name == 'fight_startpvp']
        self.assertEqual(spars, [43] + [44] * 10)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertEqual(result['skippedCandidates'][0]['targetRoleId'], '43')
        rejected = [row for key,row in runner.store.history
                    if key.startswith('arenaAttempt:') and row.get('status') == 'rejected']
        self.assertEqual(rejected[0]['errorCode'], 4100050)

    async def test_different_duel_defense_is_skipped_and_next_candidate_is_qualified(self):
        # One discarded win on 43, then six of the next ten on 44.
        runner, client = FakeRunner(), FakeClient(wins=7, targets=(43,44))
        request = client.request
        async def different_defense(command, params):
            body = await request(command, params)
            if command == 'fight_startpvp' and params['targetId'] == 43:
                body['battleData']['rightTeam']['team']['0']['id'] = 999
            return body
        client.request = different_defense
        result = await self.run_arena(runner, client, options={'targetRank':10})
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(client.count('fight_startpvp'), 11)
        self.assertEqual(client.count('fight_startareaarena'), 1)
        self.assertEqual(result['skippedCandidates'][0]['reason'], 'sparring_formation')
        self.assertEqual(result['skippedCandidates'][0]['targetRoleId'], '43')

    async def test_all_opponents_disabled_finishes_with_specific_reason_without_formal(self):
        runner = FakeRunner()
        client = FakeClient(targets=(43,44), disabled_targets=(43,44))
        result = await self.run_arena(runner, client, options={'targetRank': 10})
        self.assertEqual(result['stopReason'], 'arena_no_qualified_target')
        self.assertEqual(client.count('fight_startpvp'), 2)
        self.assertEqual(client.count('fight_startareaarena'), 0)
        self.assertIn('2名对手已关闭切磋', result['note'])
        self.assertEqual(runner.store.setting('arenaAttempt:' + ACCOUNT)['status'], 'rejected')

    async def test_other_server_rejections_are_visible_and_not_retried(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        async def refused(command, params):
            if command == 'fight_startpvp':
                client.calls.append((command, deepcopy(params)))
                raise GameError('rejected', 12345)
            return await request(command, params)
        client.request = refused
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'rejected')
        self.assertEqual(client.count('fight_startpvp'), 1)
        self.assertEqual(client.count('fight_startareaarena'), 0)
        self.assertIn('12345', result['note'])

    async def test_phase_metadata_does_not_override_successful_server_synchronization(self):
        for stage in ({'260101': {'phase': '260101'}}, {'beginner': {'phase': 'beginner'}}, {}):
            with self.subTest(stage=stage):
                runner, client = FakeRunner(), FakeClient()
                request = client.request

                async def inactive_phase(command, params):
                    body = await request(command, params)
                    if command == 'arena_startarea':
                        body['areaArena']['phaseInfo'] = stage
                    return body

                client.request = inactive_phase
                result = await self.run_arena(runner, client)
                self.assertEqual(result['stopReason'], 'arena_target_reached')
                self.assertEqual(client.count('arena_getareatarget'), 1)
                self.assertEqual(client.count('fight_startpvp'), 10)
                self.assertEqual(runner.store.setting('arenaAttempt:' + ACCOUNT)['status'], 'confirmed')

    async def test_new_phase_notification_does_not_block_candidate_selection(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        async def new_phase(command, params):
            body = await request(command, params)
            if command == 'arena_startarea':
                body['isNewPhase'] = True
            return body
        client.request = new_phase
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(client.count('fight_startpvp'), 10)

    async def test_prior_uncertain_sync_can_resynchronize_but_unknown_battles_stay_held(self):
        runner, client = FakeRunner(), FakeClient()
        runner.store.set_setting('arenaAttempt:' + ACCOUNT,
                                 {'command': 'arena_startarea', 'status': 'uncertain'})
        result = await self.run_arena(runner, client)
        self.assertEqual(result['stopReason'], 'arena_target_reached')
        self.assertEqual(client.count('fight_startareaarena'), 1)
        for command in ('fight_startareaarena', 'unknown'):
            runner, client = FakeRunner(), FakeClient()
            runner.store.set_setting('arenaAttempt:' + ACCOUNT,
                                     {'command': command, 'status': 'uncertain'})
            result = await self.run_arena(runner, client)
            self.assertEqual(result['stopReason'], 'arena_unresolved')
            self.assertEqual(client.calls, [])

    async def test_formal_timeout_is_not_counted_as_a_win(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request

        async def formal_timeout(command, params):
            body = await request(command, params)
            if command == 'fight_startareaarena':
                body['battleData']['result']['isTimeout'] = 1
            return body

        client.request = formal_timeout
        result = await self.run_arena(runner, client)
        self.assertEqual(result['battles'], 1)
        self.assertEqual(result['wins'], 0)
        self.assertEqual(result['stopReason'], 'arena_battle_shape')


if __name__ == '__main__':
    unittest.main()
