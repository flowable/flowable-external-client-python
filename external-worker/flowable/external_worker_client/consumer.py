import sys
from dataclasses import dataclass
from threading import Event
from typing import Callable, List, Optional, Union

from flowable.external_worker_client.external_worker_acquire_job_response import ExternalWorkerAcquireJobResponse
from flowable.external_worker_client.restclient import FlowableExternalWorkerRestClient
from flowable.external_worker_client.worker_result import WorkResult
from flowable.external_worker_client.worker_result_builder import WorkerResultBuilder

CallbackHandlerType = Union[
    Callable[[ExternalWorkerAcquireJobResponse, WorkerResultBuilder], WorkResult],
    Callable[[ExternalWorkerAcquireJobResponse, WorkerResultBuilder], None]
]

# Called as on_error(subscription, error, job). ``job`` is None when the failure
# was not tied to one job, such as a failed acquire.
ErrorHandlerType = Callable[["ExternalWorkerSubscription", Exception, Optional[ExternalWorkerAcquireJobResponse]], None]


@dataclass
class SubscriptionParams(object):
    """Everything a consumer needs to poll for and process jobs on one topic."""

    topic: str
    callback_handler: CallbackHandlerType
    lock_duration: str = "PT1M"
    number_of_retries: int = 5
    scope_type: str = None
    wait_period_seconds: int = 30
    number_of_tasks: int = 1
    concurrency: int = 1
    on_error: ErrorHandlerType = None


class Consumer(object):
    """Polls for jobs on one topic and hands each one to the callback handler.

    Acquiring and processing happen on the same thread, so a consumer never
    polls while it still has work in hand, and it polls again straight away
    while jobs keep coming back.
    """

    def __init__(
            self,
            params: SubscriptionParams,
            rest_client: FlowableExternalWorkerRestClient,
            event: Event,
            index: int = 1
    ):
        self._params = params
        self._rest_client = rest_client
        self._event = event
        self._index = index
        self._subscription = None

    def attach(self, subscription) -> None:
        """Give the consumer the subscription to pass to on_error."""
        self._subscription = subscription

    def run(self) -> None:
        while not self._event.is_set():
            jobs = self._acquire()

            if jobs is None:
                # The acquire failed and has already been reported. Back off
                # rather than hammering an engine that is refusing us.
                if not self._idle():
                    return
                continue

            if len(jobs) == 0:
                if not self._idle():
                    return
                continue

            for job in jobs:
                # Stop between jobs rather than mid-job. Jobs left in this batch
                # stay locked until their lock expires, after which the engine
                # hands them to another worker.
                if self._event.is_set():
                    return
                self._process(job)

            # Jobs were returned, so poll again straight away.

    def _acquire(self) -> Optional[List[ExternalWorkerAcquireJobResponse]]:
        """Acquire a batch of jobs, or None if the attempt failed.

        A failure must not escape: this runs as a thread target, so an exception
        here would kill the consumer and leave the subscription quietly short of
        a worker.
        """
        params = self._params
        try:
            return self._rest_client.acquire_jobs(
                params.topic,
                params.lock_duration,
                params.number_of_tasks,
                number_of_retries=params.number_of_retries,
                scope_type=params.scope_type,
            )
        except Exception as e:
            self._report(e, None)
            return None

    def _process(self, job: ExternalWorkerAcquireJobResponse) -> None:
        """Hand one job to the callback handler and report the result."""
        try:
            result = self._params.callback_handler(job, WorkerResultBuilder(job))
        except Exception as e:
            # The handler failed, so tell the engine the job failed.
            self._report(e, job)
            self._fail_job(job, e)
            return

        # Reporting the result is separate from running the handler: if the
        # engine refuses the result there is no point telling it the job failed,
        # and doing so would fail in the same way.
        try:
            if result is not None:
                result.execute(self._rest_client)
            else:
                self._rest_client.complete_job(job.id)
        except Exception as e:
            self._report(e, job)

    def _fail_job(self, job: ExternalWorkerAcquireJobResponse, error: Exception) -> None:
        try:
            self._rest_client.fail_job(job.id, error.__str__())
        except Exception as e:
            self._report(e, job)

    def _idle(self) -> bool:
        """Wait for the polling interval. False if asked to stop while waiting.

        Waiting on the event rather than sleeping means unsubscribing is noticed
        straight away instead of after the rest of the interval.
        """
        self._event.wait(self._params.wait_period_seconds)
        return not self._event.is_set()

    def _report(self, error: Exception, job: Optional[ExternalWorkerAcquireJobResponse]) -> None:
        """Hand a problem to on_error, or print it when there is no handler."""
        on_error = self._params.on_error
        if on_error is None:
            where = ' for job ' + job.id if job is not None else ''
            print('An error occurred in consumer %d%s' % (self._index, where), file=sys.stderr)
            print(error, file=sys.stderr)
            return

        try:
            on_error(self._subscription, error, job)
        except Exception as e:
            # A failing error handler must not take the consumer down with it.
            print('The on_error handler raised an exception', file=sys.stderr)
            print(e, file=sys.stderr)
