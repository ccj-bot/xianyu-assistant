"""Guard lifecycle with the real SQLite queue and offline arena transport."""
import asyncio
import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import arena_guard
import arena_task
from arena_guard import configure_guard, guard_tick, public_guard
from arena_policy import BJ
from jobs import Runner
from storage import Store
import test_arena_queue as fixture


NOON = dt.datetime(2026, 10, 25, 12, tzinfo=BJ)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.factory = fixture.Factory()
        self.runner = self.make_runner()
        self.aid = self.store.save_verified_account('五吴', '无双', 'offline',
            {'url': 'wss://arena.example.invalid/agent', 'roleToken': 'OFFLINE',
             'sessionProvider': 'wushuang', 'serverId': 1}, {'roleId': '42', 'serverId': 1})
        self.factory.scenario = fixture.Scenario(self.store, self.aid)
        self.patches = [patch.object(arena_guard, 'local_now', return_value=NOON),
                        patch.object(arena_task, 'resolve_arena_runtime', AsyncMock(return_value=fixture.RUNTIME)),
                        patch.object(arena_task, 'wait_interval', AsyncMock())]
        for p in self.patches: p.start()
        self.save()

    def make_runner(self):
        return Runner(self.store, client_factory=fixture.forbidden_client,
                      session_hub=fixture.Hub(), arena_factory=self.factory)

    def save(self, target=10, floor=10):
        configure_guard(self.runner, [self.aid], 'save', {'targetRank': target, 'floorRank': floor})

    def start(self):
        configure_guard(self.runner, [self.aid], 'start')

    def record(self):
        return self.store.setting('arenaGuard:' + self.aid)

    async def tick(self, clock=NOON):
        guard_tick(self.runner, clock=clock)
        await asyncio.gather(*list(self.runner.guard_tasks.values()))

    async def finish_jobs(self):
        await asyncio.gather(*list(self.runner.tasks.values()))
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        await self.runner.close()
        for p in reversed(self.patches): p.stop()
        self.store.db.close()
        self.temp.cleanup()

    async def test_save_does_not_start_and_public_hides_origin(self):
        await self.tick()
        self.assertFalse(self.record()['enabled'])
        self.assertFalse(self.factory.clients)
        self.assertNotIn('identity', public_guard(self.record()))

    async def test_real_queue_deduplicates_then_holds_target_then_recovers_drop(self):
        self.start()
        guard_tick(self.runner, clock=NOON)
        first = list(self.runner.guard_tasks.values())
        guard_tick(self.runner, clock=NOON)
        self.assertEqual(first, list(self.runner.guard_tasks.values()))
        await asyncio.gather(*first)
        await self.finish_jobs()
        self.assertEqual(self.factory.scenario.count('fight_startareaarena'), 1)
        self.assertEqual(self.store.setting('arenaRun:' + self.aid)['currentRank'], 5)
        later = NOON + dt.timedelta(minutes=4)
        with patch.object(arena_guard, 'local_now', return_value=later):
            await self.tick(later)
        self.assertEqual(self.record()['state'], 'guarding')
        self.assertEqual(self.factory.scenario.count('fight_startareaarena'), 1)
        self.factory.scenario.rank = 20
        self.factory.scenario.tickets = 12
        self.factory.scenario.sparrings = 0
        later += dt.timedelta(minutes=2)
        with patch.object(arena_guard, 'local_now', return_value=later):
            await self.tick(later)
            await self.finish_jobs()
        self.assertEqual(self.factory.scenario.count('fight_startareaarena'), 2)

    async def test_at_target_reads_only_role_and_rank(self):
        self.factory.scenario.rank = 5
        self.start()
        await self.tick()
        self.assertEqual([name for name, _ in self.factory.scenario.calls],
                         ['role_getroleinfo', 'arena_getarearank', 'role_getroleinfo'])
        self.assertEqual(self.record()['state'], 'guarding')
        self.assertFalse(self.runner.tasks)
        self.assertEqual(self.factory.scenario.calls[1][1], {'rankType': 2, 'minRank': 0, 'maxRank': 0})

    async def test_transient_rank_read_retries_without_challenging(self):
        self.start()
        original = self.factory.scenario.request
        async def request(command, params):
            if command == 'arena_getarearank': raise OSError('offline transient failure')
            return await original(command, params)
        self.factory.scenario.request = request
        await self.tick()
        self.assertTrue(self.record()['enabled'])
        self.assertFalse(self.runner.tasks)
        self.assertEqual(self.record()['nextCheckAt'], NOON.timestamp() + 120)

    async def test_uncertain_formal_never_requeued(self):
        self.factory.scenario.uncertain = True
        self.start()
        await self.tick()
        await self.finish_jobs()
        await self.tick(NOON + dt.timedelta(minutes=5))
        self.assertEqual(self.factory.scenario.count('fight_startareaarena'), 1)
        self.assertEqual(self.record()['state'], 'held')
        self.assertFalse(self.record()['enabled'])

    async def test_stop_owned_job_disables_guard(self):
        self.start()
        await self.tick()
        jid = self.record()['lastJobId']
        self.runner.control(jid, 'stop')
        await self.finish_jobs()
        await self.tick(NOON + dt.timedelta(minutes=5))
        self.assertFalse(self.record()['enabled'])
        self.assertEqual(self.record()['state'], 'stopped')

    async def test_cutoff_and_next_day_do_not_start(self):
        self.start()
        await self.tick(NOON.replace(hour=22))
        self.assertEqual(self.record()['state'], 'ended')
        self.assertFalse(self.factory.clients)
        configure_guard(self.runner, [self.aid], 'start', clock=NOON.replace(hour=23))
        self.assertFalse(self.record()['enabled'])
        self.start()
        await self.tick(NOON + dt.timedelta(days=1))
        self.assertFalse(self.factory.clients)
        self.assertFalse(self.record()['enabled'])

    async def test_resume_same_day_after_restart(self):
        self.factory.scenario.rank = 5
        self.start()
        await self.runner.close()
        self.runner = self.make_runner()
        await self.tick()
        self.assertEqual(self.record()['state'], 'guarding')

    async def test_identity_changed_does_not_connect(self):
        self.start()
        self.store.mark_account(self.aid, 'verified', {'roleId': '43', 'serverId': 1})
        await self.tick()
        self.assertFalse(self.factory.clients)
        self.assertFalse(self.record()['enabled'])

    async def test_stop_during_rank_read_prevents_queue(self):
        self.start()
        original = self.factory.scenario.request
        async def request(command, params):
            result = await original(command, params)
            if command == 'arena_getarearank':
                configure_guard(self.runner, [self.aid], 'stop')
            return result
        self.factory.scenario.request = request
        await self.tick()
        self.assertFalse(self.runner.tasks)
        self.assertEqual(self.factory.scenario.count('fight_startareaarena'), 0)

    async def test_changed_goal_during_read_discards_old_observation(self):
        self.start()
        original = self.factory.scenario.request
        async def request(command, params):
            result = await original(command, params)
            if command == 'arena_getarearank': self.save(3, 5)
            return result
        self.factory.scenario.request = request
        await self.tick()
        self.assertFalse(self.runner.tasks)
        self.assertEqual(self.record()['targetRank'], 3)

    async def test_no_unconfigured_account_is_added(self):
        other = self.store.save_verified_account('姜维', '无双', 'offline',
            {'url': 'wss://arena.example.invalid/agent', 'roleToken': 'OFFLINE',
             'sessionProvider': 'wushuang', 'serverId': 1}, {'roleId': '99', 'serverId': 1})
        self.factory.scenario.rank = 5
        self.start()
        await self.tick()
        self.assertIsNone(self.store.setting('arenaGuard:' + other))
        self.assertEqual(len(self.factory.clients), 1)

    async def test_batch_validation_does_not_partially_save(self):
        before = self.record()
        with self.assertRaises(ValueError):
            configure_guard(self.runner, [self.aid, 'missing'], 'save', {'targetRank': 3})
        self.assertEqual(self.record(), before)


if __name__ == '__main__': unittest.main()
