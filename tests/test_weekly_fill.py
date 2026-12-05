"""Current-round filling through the real weekly helper and offline fixtures."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameError, role_summary
from jobs import StopRequested
from storage import Store
from task_control import WorkflowStopRequested
from weekly_fill import run_weekly_fill, weekly_fill_options
import weekly_task
import test_weekly_events as base
import test_weekly_queue as queue_fixture
import test_rewards_queue as pacing_fixture


class FixtureRunner:
    def __init__(self, store):
        self.store, self.control_versions, self.items = store, {}, []
        self.hub = SimpleNamespace(provider=lambda credentials: credentials['sessionProvider'])
        self.stop, self.paused = False, False
        self.waiting, self.resume = asyncio.Event(), asyncio.Event()

    async def checkpoint(self, job_id, account_id):
        if self.stop:
            raise StopRequested()
        if self.paused:
            self.waiting.set()
            await self.resume.wait()
        if self.stop:
            raise StopRequested()

    def item(self, *args):
        self.items.append(args)


class WeeklyFillOptionsTests(unittest.TestCase):
    def test_only_current_round_options_are_accepted_and_copied(self):
        self.assertEqual(weekly_fill_options(), {'eventTypes': [1, 2], 'maxActions': 5000})
        raw = {'eventTypes': [2], 'maxActions': 3}
        copied = weekly_fill_options(raw)
        raw['eventTypes'].append(1)
        self.assertEqual(copied, {'eventTypes': [2], 'maxActions': 3})
        for raw in ([], False, {'targetRounds': 1}, {'eventTypes': [1], 'targetRounds': None},
                    {'eventTypes': []}, {'eventTypes': [1, 1]}, {'eventTypes': [True]},
                    {'eventTypes': [3]}, {'maxActions': 0}, {'maxActions': True},
                    {'maxActions': 5001}, {'maxActions': '3'}, {'execute': True}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                weekly_fill_options(raw)


class WeeklyFillTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = Path(__file__).resolve().parents[1]
        (workspace / 'work').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='weekly-fill-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.runner = FixtureRunner(self.store)
        self.scenario = queue_fixture.Scenario('dream')
        self.credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'fill-private-fixture',
                            'sessionProvider': 'dream', 'serverId': base.SID}
        self.summary = role_summary(self.scenario.body, self.credentials)
        self.account = self.store.save_verified_account('补当前轮离线fixture', '梦想', 'fixture',
                                                         self.credentials, self.summary)
        self.store.set_setting('weeklyConfig:dream:' + str(base.SID), base.config())
        self.pacing = patch.object(weekly_task, 'asyncio', pacing_fixture.FastPacing())
        self.pacing.start()

    async def asyncTearDown(self):
        self.pacing.stop()
        self.store.db.close()
        self.temp.cleanup()

    def progress(self, recruit=(1, 15), box=(1, 50)):
        base.set_progress(self.scenario.activity, 1, *recruit)
        base.set_progress(self.scenario.activity, 2, *box)

    async def run_fill(self, options=None):
        return await run_weekly_fill(self.runner, 'job', self.account, self.scenario,
                                      self.credentials, {}, self.summary, options)

    def requests(self, command):
        return [params for name, params in self.scenario.calls if name == command]

    def public(self):
        return self.store.setting('weekly:' + self.account)

    async def test_two_events_fill_only_initial_current_round_not_all_available_rounds(self):
        self.progress()
        result = await self.run_fill()
        self.assertEqual(sum(row['recruitNumber'] for row in self.requests('hero_recruit')), 5)
        self.assertEqual(sum(row['number'] for row in self.requests('item_openbox')), 1)
        self.assertEqual({event['type'] for event in result['events']}, {1, 2})
        self.assertEqual({target['targetRounds'] for target in result['fillTargets']}, {1})
        self.assertEqual(result['attemptedActions'], 6)
        self.assertEqual(result['completedActions'], 6)
        self.assertEqual(result['requestedMaterials'], {'1001': 5, '2004': 1})
        self.assertEqual(result['progressGained'], {'1': 5, '2': 50})
        self.assertTrue(result['fillCurrentRound'])
        self.assertEqual({event['type'] for event in result['roundRewards']}, {1, 2})
        self.assertFalse(any(command.startswith('activity_claim') for command, _ in self.scenario.calls))
        self.assertNotIn('fill-private-fixture', repr(result))

    async def test_single_event_selection_leaves_other_materials_untouched(self):
        self.progress()
        result = await self.run_fill({'eventTypes': [2]})
        self.assertEqual(self.requests('hero_recruit'), [])
        self.assertEqual(sum(row['number'] for row in self.requests('item_openbox')), 1)
        self.assertEqual({event['type'] for event in result['events']}, {2})
        self.assertEqual(result['attemptedActions'], 1)

    async def test_action_budget_is_shared_by_both_events_and_not_doubled(self):
        self.progress()
        result = await self.run_fill({'eventTypes': [1, 2], 'maxActions': 3})
        self.assertEqual(len(self.scenario.writes()), 3)
        self.assertEqual(result['attemptedActions'], 3)
        self.assertEqual(result['completedActions'], 3)
        self.assertEqual(self.requests('item_openbox'), [])
        self.assertEqual({event['type'] for event in result['events']}, {1, 2})
        self.assertIn('fill_action_limit', {row['code'] for row in result['blocked']})

    async def test_second_event_receives_only_remaining_action_budget(self):
        self.progress(recruit=(1, 19), box=(1, 50))
        result = await self.run_fill({'eventTypes': [1, 2], 'maxActions': 2})
        self.assertEqual(len(self.scenario.writes()), 2)
        self.assertEqual(len(self.requests('hero_recruit')), 1)
        self.assertEqual(len(self.requests('item_openbox')), 1)
        self.assertEqual(result['attemptedActions'], 2)

    async def test_both_final_rounds_already_complete_never_consume_anything(self):
        self.progress(recruit=(2, 20), box=(2, 100))
        result = await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])
        self.assertEqual(result['attemptedActions'], 0)
        self.assertEqual(result['completedActions'], 0)
        self.assertEqual({event['type'] for event in result['roundRewards']}, {1, 2})

    async def test_current_round_is_frozen_separately_for_each_event(self):
        self.progress(recruit=(1, 19), box=(2, 50))
        result = await self.run_fill()
        self.assertEqual({target['type']: target['targetRounds'] for target in result['fillTargets']}, {1: 1, 2: 2})
        self.assertEqual(result['requestedMaterials'], {'1001': 1, '2004': 1})

    async def test_two_event_view_stays_merged_during_second_event_dispatch(self):
        self.progress(recruit=(1, 19))
        seen = []

        async def inspect(command, params):
            if command == 'item_openbox':
                current = self.public()
                seen.append(current)
                self.assertEqual({event['type'] for event in current['events']}, {1, 2})
                self.assertGreaterEqual(current['completedActions'], 1)
                self.assertEqual({event['type'] for event in current['roundRewards']}, {1})
            return pacing_fixture.DEFAULT

        self.scenario.write_handler = inspect
        await self.run_fill()
        self.assertEqual(len(seen), 1)

    async def test_unknown_first_write_stops_before_second_event_and_keeps_both_views(self):
        self.progress(recruit=(1, 19))

        async def uncertain(command, params):
            raise GameError('uncertain')

        self.scenario.write_handler = uncertain
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(len(self.scenario.writes()), 1)
        self.assertEqual(self.requests('item_openbox'), [])
        current = self.public()
        self.assertEqual(current['status'], 'uncertain')
        self.assertEqual({event['type'] for event in current['events']}, {1, 2})
        self.assertEqual(current['attemptedActions'], 1)
        self.assertEqual(current['lastAction']['status'], 'uncertain')

    async def test_explicit_rejection_can_continue_to_independent_second_event(self):
        self.progress(recruit=(1, 19))

        async def reject_recruit(command, params):
            if command == 'hero_recruit':
                raise GameError('rejected', 1)
            return pacing_fixture.DEFAULT

        self.scenario.write_handler = reject_recruit
        result = await self.run_fill()
        self.assertEqual(len(self.requests('hero_recruit')), 1)
        self.assertEqual(len(self.requests('item_openbox')), 1)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['attemptedActions'], 2)
        self.assertEqual(result['completedActions'], 1)

    async def test_period_change_before_first_dispatch_stops_without_material_use(self):
        self.progress()

        async def change_period(reads):
            if reads == 2:
                entry = self.scenario.activity['activity']['activity'][0]
                entry['openTime'] += 1000
                self.scenario.activity['activity']['myTotalInfo']['1']['openTime'] += 1

        self.scenario.activity_handler = change_period
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])
        self.assertEqual(self.public()['status'], 'uncertain')

    async def test_rule_change_in_same_period_stops_before_material_use(self):
        self.progress()

        async def change_rules(reads):
            if reads == 2:
                self.scenario.activity['activity']['activity'][0]['data']['rounds'] = 3

        self.scenario.activity_handler = change_rules
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])

    async def test_version_change_stops_before_any_dispatch(self):
        self.progress()
        self.scenario.version_body = {'dataBundleVer': 'another-version'}
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])
        self.assertEqual(self.public()['status'], 'uncertain')

    async def test_period_change_after_dispatch_is_unknown_and_stops_next_event(self):
        self.progress(recruit=(1, 19))

        async def change_after_write(reads):
            if reads == 3:
                self.scenario.activity['activity']['activity'][0]['endTime'] += 1000

        self.scenario.activity_handler = change_after_write
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(len(self.scenario.writes()), 1)
        self.assertEqual(self.requests('item_openbox'), [])
        self.assertEqual(self.public()['status'], 'uncertain')

    async def test_internal_stop_propagates_and_does_not_start_second_event(self):
        self.progress(recruit=(1, 19))

        async def stop(command, params):
            self.runner.stop = True
            return pacing_fixture.DEFAULT

        self.scenario.write_handler = stop
        with self.assertRaises(WorkflowStopRequested):
            await self.run_fill()
        self.assertEqual(self.public()['status'], 'stopped')
        self.assertEqual(len(self.scenario.writes()), 1)
        self.assertEqual(self.requests('item_openbox'), [])

    async def test_cancellation_retains_both_views_and_unknown_action(self):
        self.progress(recruit=(1, 19))
        entered = asyncio.Event()

        async def hang(command, params):
            entered.set()
            await asyncio.Event().wait()

        self.scenario.write_handler = hang
        task = asyncio.create_task(self.run_fill())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        current = self.public()
        self.assertEqual(current['status'], 'interrupted')
        self.assertEqual({event['type'] for event in current['events']}, {1, 2})
        self.assertEqual(current['lastAction']['status'], 'uncertain')
        self.assertEqual(self.requests('item_openbox'), [])

    async def test_pause_discards_snapshot_then_detects_changed_period_on_resume(self):
        self.progress()

        async def pause(reads):
            if reads == 2:
                self.runner.paused = True
                self.runner.control_versions['job'] = 1

        self.scenario.activity_handler = pause
        task = asyncio.create_task(self.run_fill())
        await asyncio.wait_for(self.runner.waiting.wait(), 2)
        self.assertEqual(self.scenario.writes(), [])
        self.scenario.activity['activity']['activity'][0]['endTime'] += 1000
        self.runner.paused = False
        self.runner.resume.set()
        with self.assertRaises(GameError):
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.scenario.writes(), [])

    async def test_missing_material_rules_remain_partial_without_invented_consumption(self):
        self.progress()
        cfg = base.config()
        cfg['tables'] = {}
        self.store.set_setting('weeklyConfig:dream:' + str(base.SID), cfg)
        result = await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])
        self.assertEqual(result['status'], 'partial')
        self.assertEqual({event['type'] for event in result['events']}, {1, 2})

    async def test_all_supported_providers_use_their_own_fresh_current_round(self):
        for provider, game in (('cs', '创世'), ('wushuang', '无双'), ('dream', '梦想')):
            with self.subTest(provider=provider):
                self.scenario = queue_fixture.Scenario(provider)
                self.credentials['sessionProvider'] = provider
                self.summary = role_summary(self.scenario.body, self.credentials)
                self.account = self.store.save_verified_account(provider + '-fill', game, 'fixture',
                                                                self.credentials, self.summary)
                self.store.set_setting('weeklyConfig:' + provider + ':' + str(base.SID), base.config(provider))
                self.progress(recruit=(1, 19), box=(1, 50))
                result = await self.run_fill()
                self.assertEqual(result['provider'], provider)
                self.assertEqual(result['attemptedActions'], 2)
                self.assertEqual(result['requestedMaterials'], {'1001': 1, '2004': 1})

    async def test_same_version_material_rule_change_stops_before_dispatch(self):
        self.progress()

        async def change_candidate(reads):
            if reads == 2:
                cfg = base.config()
                cfg['confirmedBoxScores']['2004'] = 51
                self.store.set_setting('weeklyConfig:dream:' + str(base.SID), cfg)

        self.scenario.activity_handler = change_candidate
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(self.scenario.writes(), [])
        self.assertEqual(self.public()['status'], 'uncertain')

    async def test_role_change_after_first_write_is_unknown_and_never_starts_second_event(self):
        self.progress(recruit=(1, 19))

        async def change_role(command, params):
            self.scenario.body['role']['roleId'] += 1
            return pacing_fixture.DEFAULT

        self.scenario.write_handler = change_role
        with self.assertRaises(GameError):
            await self.run_fill()
        self.assertEqual(len(self.scenario.writes()), 1)
        self.assertEqual(self.requests('item_openbox'), [])
        self.assertEqual(self.public()['status'], 'uncertain')


if __name__ == '__main__':
    unittest.main()
