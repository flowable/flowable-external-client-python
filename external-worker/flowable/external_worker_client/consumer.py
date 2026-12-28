import sys
from dataclasses import dataclass
from threading import Event
from typing import Callable, List, Optional, Union

from flowable.external_worker_client.external_worker_acquire_job_response import ExternalWorkerAcquireJobResponse
from flowable.external_worker_client.flowable_rest_exception import FlowableRestException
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
                # Stop between jobs rather than mid-job, but keep working
                # through a batch already in hand while unsubscribe is still
                # prepared to wait. Anything not reached stays locked until its
                # lock expires, after which the engine hands it to another
                # worker, so draining here avoids stranding where it can.
                if self._event.is_set() and not self._may_keep_draining():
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

        # Reporting the result is separate from running the handler, because
        # what to do about a failure depends on how it failed. Note what the
        # client had sent beforehand, so a failure can be placed on one side or
        # the other of the request actually going out.
        sent_before = self._rest_client.requests_sent
        try:
            if result is not None:
                result.execute(self._rest_client)
            else:
                self._rest_client.complete_job(job.id)
        except Exception as e:
            # Read the count before reporting: on_error runs arbitrary caller
            # code, and anything it sends on this client would otherwise look
            # like the result having gone out.
            sent_after = self._rest_client.requests_sent
            self._report(e, job)
            if _result_was_not_applied(e, sent_before, sent_after):
                # The job is still ours and the result will fail the same way
                # every time, so fail it rather than letting the lock expire and
                # the same job come back for ever without ever using a retry.
                self._fail_job(job, e)

    def _fail_job(self, job: ExternalWorkerAcquireJobResponse, error: Exception) -> None:
        try:
            self._rest_client.fail_job(job.id, error.__str__())
        except Exception as e:
            self._report(e, job)

    def _may_keep_draining(self) -> bool:
        """Whether a stopping consumer may still start the next job in its batch."""
        subscription = self._subscription
        return subscription is not None and subscription._drain_budget_remains()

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


def _result_was_not_applied(error: Exception, sent_before, sent_after) -> bool:
    """Whether a failed result post is worth reporting to the engine as a failure.

    Only when the result definitely was not applied and the job is still ours:

    - a 400, meaning the engine read the result and refused its content. Sending
      it again would fail identically, so the job needs a retry used up rather
      than the lock quietly expiring and the same job coming back for ever.
    - a failure before anything was sent, such as a result that will not
      serialise or a handler returning something that is not a WorkResult.

    Everything else is left alone. A 401, 403, 404 or 409 would refuse the
    failure for the same reason it refused the result, and for a 5xx, a dropped
    connection, or an error raised once the request was already on its way, the
    engine may have applied the result - failing the job would then undo work
    that succeeded.

    Whether anything was sent is counted by the client rather than guessed from
    the exception, which cannot tell: a response hook raising TypeError after a
    job was completed looks exactly like a body that could not be built. When
    the client cannot tell, assume something was sent.
    """
    if isinstance(error, FlowableRestException):
        return error.status_code == 400
    if sent_before is None or sent_after is None:
        return False
    return sent_after == sent_before
