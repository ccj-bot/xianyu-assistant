"""Short-lived per-account connections for status reads and manual item use."""
import asyncio
import contextlib
from copy import deepcopy


class WarmSessions:
    def __init__(self, ttl=60):
        self.ttl=ttl;self.idle={};self.revisions={};self.closing=set()

    @staticmethod
    def alive(client):
        ws=getattr(client,'ws',None)
        return not (ws is not None and ws.closed) and not any(t.done() for t in getattr(client,'tasks',[]))

    def invalidate(self, account_id):
        self.revisions[account_id]=self.revisions.get(account_id,0)+1

    async def drop(self, account_id):
        self.invalidate(account_id)
        row=self.idle.pop(account_id,None)
        if row:
            row['timer'].cancel();await row['stack'].aclose()

    def expire(self, account_id, row):
        if self.idle.get(account_id) is not row:return
        self.idle.pop(account_id,None)
        task=asyncio.create_task(row['stack'].aclose());self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    @contextlib.asynccontextmanager
    async def lease(self, account_id, credentials, factory):
        row=self.idle.pop(account_id,None)
        if row:
            row['timer'].cancel()
            if row['credentials']!=credentials or row['factory']!=factory or not self.alive(row['client']):
                await row['stack'].aclose();row=None
        stack=row['stack'] if row else contextlib.AsyncExitStack()
        revision=self.revisions.get(account_id,0);success=False
        try:
            client=row['client'] if row else await stack.enter_async_context(factory(credentials))
            yield client
            success=True
        finally:
            if success and revision==self.revisions.get(account_id,0) and self.alive(client):
                row={'stack':stack,'client':client,'credentials':deepcopy(credentials),'factory':factory}
                row['timer']=asyncio.get_running_loop().call_later(self.ttl,self.expire,account_id,row)
                self.idle[account_id]=row
            else:await stack.aclose()

    async def close(self):
        for account_id in list(self.idle):await self.drop(account_id)
        if self.closing:await asyncio.gather(*self.closing,return_exceptions=True)
