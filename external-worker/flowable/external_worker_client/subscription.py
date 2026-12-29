import math
import threading
import time
from typing import List


class ExternalWorkerSubscription(object):
    """A running subscription. Created by ExternalWorkerClient.subscribe."""

    def __init__(self, threads: List[threading.Thread], event: threading.Event):
        self.threads = threads
        self.event = event
        # How long consumers may keep working through an already-acquired batch
        # after being asked to stop. None means stop at the next job boundary.
        # Guarded because stop and unsubscribe can both change it, from any
        # thread, including a consumer's own inside an on_error handler.
        self._lock = threading.Lock()
        self._drain_until = None

    @property
    def thread(self) -> threading.Thread:
        """The first consumer thread.

        Kept for callers written against single-consumer subscriptions; use
        ``threads`` to see all of them.
        """
        return self.threads[0]

    def stop(self) -> None:
        """Ask the consumers to stop, without waiting for them.

        Consumers finish the job they are on and then return, so jobs left in an
        acquired batch stay locked until their lock expires. Use ``unsubscribe``
        instead if you would rather let them work through the batch first.

        Use this rather than ``unsubscribe`` when stopping from inside an
        ``on_error`` callback: that callback runs on a consumer thread, and
        joining the thread you are running on raises RuntimeError.

        It also cancels any draining already under way. Something that makes a
        caller stop mid-drain, such as the engine refusing to talk to it, is a
        reason to put the batch down rather than keep working through it.
        """
        with self._lock:
            self._drain_until = None
            self.event.set()

    def _drain_budget_remains(self) -> bool:
        """Whether a stopping consumer may still start the next job in its batch."""
        with self._lock:
            until = self._drain_until
        if until is None:
            return False
        return time.monotonic() < until

    def unsubscribe(self, timeout: float = None) -> bool:
        """Ask the consumers to stop and wait for them to finish.

        Returns whether every consumer stopped. A False means at least one is
        still running and may still be reporting a result, so shutting down on
        the assumption that everything has finished would cut it off. Without a
        timeout this waits however long it takes and always returns True.

        ``timeout`` is the budget for the whole subscription rather than for
        each consumer, and consumers spend it: rather than abandoning the batch
        they already hold, they keep working through it while the budget lasts.
        Without a timeout they finish the batch. Whatever is left when the
        budget runs out stays locked until its lock expires, and the engine then
        hands those jobs to another worker.

        Calling this after ``stop`` only waits. A stop already asked them to
        finish at the next job, and that is not undone here.

        An HTTP request already in flight is not cancelled, so allow for the
        client's timeout as well as the slowest callback when choosing one.
        """
        # Let consumers work through the batch they already hold, for as long as
        # the caller is prepared to wait. Anything left is stranded until its
        # lock expires, so spending the budget here avoids that where possible.
        # Set before the event, so a consumer cannot see the stop without it.
        #
        # Not if they have already been told to stop: stop() means stop at the
        # next job, and waiting for them afterwards should not quietly turn that
        # into working through the rest of the batch.
        with self._lock:
            if not self.event.is_set():
                self._drain_until = math.inf if timeout is None else time.monotonic() + timeout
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
