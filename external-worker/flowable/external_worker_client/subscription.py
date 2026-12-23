import threading
import time
from typing import List


class ExternalWorkerSubscription(object):
    """A running subscription. Created by ExternalWorkerClient.subscribe."""

    def __init__(self, threads: List[threading.Thread], event: threading.Event):
        self.threads = threads
        self.event = event

    @property
    def thread(self) -> threading.Thread:
        """The first consumer thread.

        Kept for callers written against single-consumer subscriptions; use
        ``threads`` to see all of them.
        """
        return self.threads[0]

    def stop(self) -> None:
        """Ask the consumers to stop, without waiting for them.

        Use this rather than ``unsubscribe`` when stopping from inside an
        ``on_error`` callback: that callback runs on a consumer thread, and
        joining the thread you are running on raises RuntimeError.
        """
        self.event.set()

    def unsubscribe(self, timeout: float = None) -> bool:
        """Ask the consumers to stop and wait for them to finish.

        Returns whether every consumer stopped. A False means at least one is
        still running and may still be reporting a result, so shutting down on
        the assumption that everything has finished would cut it off. Without a
        timeout this waits however long it takes and always returns True.

        ``timeout`` is the budget for the whole subscription rather than for
        each consumer. Consumers finish the job they are working on before
        returning, so any jobs left in an acquired batch stay locked until their
        lock expires and the engine hands them to another worker. An HTTP
        request already in flight is not cancelled either, so allow for the
        client's timeout as well as the slowest callback when choosing one.
        """
        self.event.set()

        if timeout is None:
            for thread in self.threads:
                thread.join()
            return True

        deadline = time.monotonic() + timeout
        for thread in self.threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(remaining)

        return not self.is_running()

    def is_running(self) -> bool:
        """Whether any consumer is still running."""
        return any(thread.is_alive() for thread in self.threads)
