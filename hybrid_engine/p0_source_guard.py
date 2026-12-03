"""P0 transport/single-flight controls. No forecast or admission mutations."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
import threading

COOLDOWN=900
FAILURE_STATUSES=frozenset(('SOURCE_TIMEOUT','SOURCE_TOTAL_TIMEOUT','SOURCE_NETWORK_ERROR',
    'SOURCE_UNAVAILABLE','SOURCE_ACCESS_DENIED','SOURCE_RATE_LIMITED'))


class SourceDeferred(RuntimeError):
    """Stop this source operation; never convert a stale receipt to 200."""
    def __init__(self,message,failure=None):
        super().__init__(message)
        self.failure=dict(failure or {})


def is_failure(receipt):
    return (receipt.get('http_status') in (401,403,429)
            or receipt.get('status') in FAILURE_STATUSES)


class SingleFlight:
    def __init__(self):
        self.lock=threading.Lock()
        self.pending={}

    def run(self,key,fn):
        with self.lock:
            future=self.pending.get(key)
            owner=future is None
            if owner:
                future=Future()
                self.pending[key]=future
        if owner:
            try:
                future.set_result(fn())
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                with self.lock:
                    self.pending.pop(key,None)
        return deepcopy(future.result())


class AsyncSingleFlight:
    def __init__(self):
        self.pending={}

    async def run(self,key,fn):
        task=self.pending.get(key)
        if task is None:
            task=asyncio.create_task(fn())
            self.pending[key]=task
            def done(completed):
                if self.pending.get(key) is completed:
                    self.pending.pop(key,None)
                if not completed.cancelled():
                    completed.exception()
            task.add_done_callback(done)
        result=await asyncio.shield(task)
        return dict(result) if isinstance(result,dict) else result
