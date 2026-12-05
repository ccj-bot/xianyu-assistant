import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from jobs import Runner
from storage import Store
from workload import checked_slot,PrioritySemaphore
from legacy_draw_recovery import recover_pending_draw


class WorkloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_stage_precedes_waiting_early_stage_without_extra_capacity(self):
        slots=PrioritySemaphore(1)
        await slots.acquire()
        order=[]
        async def enter(name,priority):
            await slots.acquire(priority)
            order.append(name)
            slots.release()
        tasks=[asyncio.create_task(enter('early',-2)),asyncio.create_task(enter('support',-5)),asyncio.create_task(enter('early-second',-2))]
        await asyncio.sleep(0)
        slots.release()
        await asyncio.gather(*tasks)
        self.assertEqual(order,['support','early','early-second'])
        self.assertEqual(slots._value,1)

    async def test_cancel_priority_waiter_during_handoff_preserves_capacity(self):
        slots=PrioritySemaphore(0)
        waiter=asyncio.create_task(slots.acquire(-5))
        await asyncio.sleep(0)
        slots.release()
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):await waiter
        self.assertEqual(slots._value,1)
        await asyncio.wait_for(slots.acquire(),.5)
        self.assertEqual(slots._value,0)

    async def test_background_leaves_room_for_manual_and_serializes_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            gate = asyncio.Event()
            admitted = asyncio.Queue()
            live = set()

            class Client:
                def __init__(self, credentials):
                    self.token = credentials['roleToken']
                async def __aenter__(self):
                    assert self.token not in live
                    live.add(self.token)
                    admitted.put_nowait(self.token)
                    return self
                async def request(self, *_):
                    await gate.wait()
                    return {'role': {'roleId': 42}}
                async def __aexit__(self, *_):
                    live.remove(self.token)

            runner = Runner(store, client_factory=Client)
            try:
                aids = [store.save_account(str(i), '创世', '测试', {'roleToken': str(i)}, str(i)) for i in range(4)]
                runner.create('probe', aids[:3], background=True)
                for _ in range(2):
                    await asyncio.wait_for(admitted.get(), 2)
                await asyncio.sleep(.05)
                self.assertEqual(len(live), 2)
                runner.create('probe', [aids[3]])
                self.assertEqual(await asyncio.wait_for(admitted.get(), 2), '3')
                runner.create('probe', [aids[0]], enqueue=True)
                self.assertEqual(len(live), 3)
                gate.set()
                await asyncio.wait_for(asyncio.gather(*list(runner.tasks.values())), 5)
                self.assertFalse(live)
                self.assertEqual(runner.limit._value, 3)
                self.assertEqual(runner.background_limit._value, 2)
            finally:
                gate.set()
                await runner.close()
                store.db.close()

    async def test_cancel_waiter_does_not_leak_capacity(self):
        runner = SimpleNamespace(checkpoint=AsyncMock())
        semaphore = asyncio.Semaphore(0)
        async def enter():
            async with checked_slot(runner, 'job', 'account', semaphore):
                self.fail('Cancelled waiter entered')
        waiter = asyncio.create_task(enter())
        await asyncio.sleep(.02)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        semaphore.release()
        await asyncio.wait_for(semaphore.acquire(), .5)

    async def test_stop_after_acquire_returns_capacity(self):
        runner = SimpleNamespace(checkpoint=AsyncMock(side_effect=RuntimeError('stopped')))
        semaphore = asyncio.Semaphore(1)
        with self.assertRaises(RuntimeError):
            async with checked_slot(runner, 'job', 'account', semaphore):
                self.fail('Stopped waiter entered')
        self.assertEqual(semaphore._value, 1)

    async def test_recovery_waits_for_account_then_rechecks_busy(self):
        lock = asyncio.Lock()
        await lock.acquire()
        runner = SimpleNamespace(locks={'a': lock}, store=SimpleNamespace(busy=Mock(return_value=True)))
        with patch('legacy_draw_recovery._recover_pending_draw', new_callable=AsyncMock) as recover:
            task = asyncio.create_task(recover_pending_draw(runner, 'a'))
            await asyncio.sleep(.02)
            self.assertFalse(task.done())
            lock.release()
            self.assertFalse(await task)
            recover.assert_not_called()

    async def test_recovery_single_connection_across_accounts(self):
        runner = SimpleNamespace(locks={}, store=SimpleNamespace(busy=Mock(return_value=False)))
        entered = asyncio.Queue()
        gate = asyncio.Event()
        async def recover(_, aid):
            entered.put_nowait(aid)
            await gate.wait()
            return True
        with patch('legacy_draw_recovery._recover_pending_draw', side_effect=recover):
            tasks = [asyncio.create_task(recover_pending_draw(runner, a)) for a in ('a', 'b')]
            await asyncio.wait_for(entered.get(), 1)
            await asyncio.sleep(.02)
            self.assertTrue(entered.empty())
            gate.set()
            self.assertEqual(await asyncio.gather(*tasks), [True, True])
