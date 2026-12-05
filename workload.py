"""Bound background admission while reserving normal capacity for user actions."""
import asyncio,contextlib,heapq,itertools

BACKGROUND_LIMIT=2

class PrioritySemaphore:
    """Bound background work; later farm stages get capacity before fresh growth."""
    def __init__(self,value):
        self._value=value;self.waiters=[];self.sequence=itertools.count()
    async def acquire(self,priority=0):
        if self._value>0:
            self._value-=1;return True
        future=asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiters,(priority,next(self.sequence),future))
        try:
            await future;return True
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():self.release()
            else:future.cancel()
            raise
    def release(self):
        while self.waiters:
            _,_,future=heapq.heappop(self.waiters)
            if not future.done():future.set_result(True);return
        self._value+=1

@contextlib.asynccontextmanager
async def checked_slot(runner,job_id,account_id,semaphore,*,priority=None):
    waiter=asyncio.create_task(semaphore.acquire() if priority is None else semaphore.acquire(priority));acquired=False
    try:
        while not waiter.done():
            await runner.checkpoint(job_id,account_id)
            await asyncio.wait({waiter},timeout=.2)
        acquired=await waiter
        await runner.checkpoint(job_id,account_id)
        yield
    finally:
        if acquired:semaphore.release()
        elif waiter.done() and not waiter.cancelled() and waiter.exception() is None:
            if waiter.result():semaphore.release()
        else:
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):await waiter

@contextlib.asynccontextmanager
async def execution_slot(runner,job_id,account_id,group):
    row=runner.store.db.execute('SELECT background FROM jobs WHERE id=?',(job_id,)).fetchone()
    async with contextlib.AsyncExitStack() as stack:
        if group=='normal' and row and row[0]:
            flow=runner.store.setting('dreamFarm:'+account_id,{}) or {}
            priority=-int(flow.get('step',0))
            await stack.enter_async_context(checked_slot(runner,job_id,account_id,runner.background_limit,priority=priority))
        await stack.enter_async_context(checked_slot(runner,job_id,account_id,runner.group_limits[group]))
        yield

def recovery_limit(runner):
    current=getattr(runner,'recovery_limit',None)
    if not isinstance(current,asyncio.Semaphore):
        current=asyncio.Semaphore(1);runner.recovery_limit=current
    return current
