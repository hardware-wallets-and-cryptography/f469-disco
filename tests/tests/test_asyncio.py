import asyncio
import sys
from asyncio.event import Event
from asyncio.funcs import gather, wait_for
from asyncio.lock import Lock
from unittest import TestCase

# Module level __getattr__ is disabled in this MicroPython build, so
# asyncio.gather & co are only reachable through the submodules,
# see test_lazy_top_level_attributes_are_unavailable_known_issue.


def run(coro):
    return asyncio.run(coro)


class AsyncioTest(TestCase):
    def test_gather_keeps_order(self):
        async def job(n, delay):
            await asyncio.sleep_ms(delay)
            return n

        async def main():
            return await gather(job(1, 30), job(2, 1), job(3, 10))

        self.assertEqual(run(main()), [1, 2, 3])

    def test_gather_propagates_or_returns_exceptions(self):
        async def ok():
            return 1

        async def bad():
            raise ValueError("boom")

        async def raising():
            await gather(ok(), bad())

        async def collecting():
            return await gather(ok(), bad(), return_exceptions=True)

        # `bad` finishes before gather awaits it, so the loop also reports it
        # as an unretrieved task exception; record those instead of printing
        loop = asyncio.get_event_loop()
        old_handler = loop.get_exception_handler()
        reported = []
        loop.set_exception_handler(lambda l, ctx: reported.append(ctx["exception"]))
        try:
            with self.assertRaises(ValueError) as cm:
                run(raising())
            res = run(collecting())
        finally:
            loop.set_exception_handler(old_handler)
        self.assertEqual(str(cm.exception), "boom")
        self.assertEqual(res[0], 1)
        self.assertIsInstance(res[1], ValueError)
        self.assertEqual(str(res[1]), "boom")
        # only the expected exceptions were silenced
        for er in reported:
            self.assertEqual(str(er), "boom")

    def test_wait_for_timeout_cancels_the_task(self):
        state = {"finished": False}

        async def slow():
            await asyncio.sleep_ms(300)
            state["finished"] = True

        async def main():
            await wait_for(slow(), 0.02)

        with self.assertRaises(asyncio.TimeoutError):
            run(main())
        self.assertFalse(state["finished"])

    def test_wait_for_returns_result_in_time(self):
        async def fast():
            await asyncio.sleep_ms(1)
            return "done"

        async def main():
            return await wait_for(fast(), 1)

        self.assertEqual(run(main()), "done")

    def test_wait_for_without_timeout(self):
        async def fast():
            return 42

        async def main():
            return await wait_for(fast(), None)

        self.assertEqual(run(main()), 42)

    def test_lock_serializes_tasks(self):
        log = []

        async def worker(lock, name):
            async with lock:
                log.append(name + ":in")
                await asyncio.sleep_ms(5)
                log.append(name + ":out")

        async def main():
            lock = Lock()
            await gather(worker(lock, "a"), worker(lock, "b"), worker(lock, "c"))
            return lock.locked()

        self.assertFalse(run(main()))
        # 3 workers, each logs in and out
        self.assertEqual(len(log), 6)
        # no interleaving of critical sections
        for i in range(0, len(log), 2):
            self.assertEqual(log[i][0], log[i + 1][0])
            self.assertEqual(log[i][1:], ":in")
            self.assertEqual(log[i + 1][1:], ":out")

    def test_lazy_top_level_attributes_are_unavailable_known_issue(self):
        """
        KNOWN ISSUE: the names libs/common/asyncio/__init__.py exposes lazily
        (`gather`, `wait_for`, `Event`, `Lock` and the stream API) can't be
        used as `asyncio.<name>` in this MicroPython build.

        __init__.py:8-28 resolves them through a module level `__getattr__`
        (taken from upstream uasyncio 3.0), which needs MICROPY_MODULE_GETATTR.
        It is off by default (micropython/py/mpconfig.h:705-706) and neither
        the unix port (micropython/ports/unix/mpconfigport.h) nor the stm32
        port (micropython/ports/stm32/) enables it - only the unix coverage
        variant does (micropython/ports/unix/mpconfigport_coverage.h:40).
        So `asyncio.gather(...)` raises AttributeError and
        `from asyncio import gather` raises ImportError. On a case-insensitive
        filesystem (e.g. macOS) `from asyncio import Lock` or `Event` is worse:
        it silently imports the asyncio/lock.py or event.py submodule instead
        of the class.

        Workaround: import from the submodules (`asyncio.funcs`,
        `asyncio.event`, `asyncio.lock`, `asyncio.stream`) as this file does.

        Expected behaviour: `asyncio.<name>` returns the object defined in its
        submodule. Fix: enable MICROPY_MODULE_GETATTR in the ports or import
        the submodules in __init__.py. This test then fails - delete it and
        use the top level names in the tests.
        """
        lazy = (
            "gather",
            "wait_for",
            "Event",
            "Lock",
            "open_connection",
            "start_server",
            "StreamReader",
            "StreamWriter",
        )
        for name in lazy:
            # the lazy loader's map is right, so enabling module __getattr__
            # is enough to fix this. The loader isn't called directly: it
            # caches the name on the module, and without module __dict__
            # support that can't be undone for the other tests.
            module = "asyncio." + asyncio._attrs[name]
            __import__(module)
            self.assertTrue(hasattr(sys.modules[module], name), module + "." + name)
            # current behaviour: the name is not reachable from the package
            with self.assertRaises(AttributeError) as cm:
                getattr(asyncio, name)
            self.assertIn(name, str(cm.exception))
        # no submodule file is named like these, so `from` import fails on
        # any filesystem (unlike Lock/Event, see above)
        for name in ("gather", "wait_for"):
            with self.assertRaises(ImportError):
                exec("from asyncio import " + name)

    def test_lock_release_without_acquire_is_rejected(self):
        with self.assertRaises(RuntimeError) as cm:
            Lock().release()
        self.assertEqual(str(cm.exception), "Lock not acquired")

    def test_lock_released_after_exception(self):
        async def main():
            lock = Lock()
            caught = False
            try:
                async with lock:
                    raise KeyError()
            except KeyError:
                caught = True
            return caught, lock.locked()

        # the exception must propagate out of `async with`, not be swallowed
        self.assertEqual(run(main()), (True, False))

    def test_event_wakes_all_waiters(self):
        woke = []

        async def waiter(ev, n):
            await ev.wait()
            woke.append(n)

        async def main():
            ev = Event()
            tasks = [asyncio.create_task(waiter(ev, i)) for i in range(3)]
            await asyncio.sleep_ms(5)
            self.assertEqual(woke, [])
            self.assertFalse(ev.is_set())
            ev.set()
            await gather(*tasks)
            self.assertTrue(ev.is_set())
            # already set - wait returns immediately
            await ev.wait()
            ev.clear()
            self.assertFalse(ev.is_set())

        run(main())
        self.assertEqual(sorted(woke), [0, 1, 2])
