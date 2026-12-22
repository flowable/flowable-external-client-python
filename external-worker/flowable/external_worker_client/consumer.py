import sys
from dataclasses import dataclass, field
from threading import Event
from typing import Callable, Union

from flowable.external_worker_client.external_worker_acquire_job_response import ExternalWorkerAcquireJobResponse
from flowable.external_worker_client.restclient import FlowableExternalWorkerRestClient
from flowable.external_worker_client.worker_result import WorkResult
from flowable.external_worker_client.worker_result_builder import WorkerResultBuilder

CallbackHandlerType = Union[
    Callable[[ExternalWorkerAcquireJobResponse, WorkerResultBuilder], WorkResult],
    Callable[[ExternalWorkerAcquireJobResponse, WorkerResultBuilder], None]
]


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


class Consumer(object):
    """Polls for jobs on one topic and hands each one to the callback handler.

    Acquiring and processing happen on the same thread, so a consumer never polls
    while it still has work in hand.
    """

    def __init__(self, params: SubscriptionParams, rest_client: FlowableExternalWorkerRestClient, event: Event):
        self._params = params
        self._rest_client = rest_client
        self._event = event

    def run(self) -> None:
        params = self._params
        while not self._event.is_set():
            jobs = self._rest_client.acquire_jobs(
                params.topic,
                params.lock_duration,
                params.number_of_tasks,
                number_of_retries=params.number_of_retries,
                scope_type=params.scope_type,
            )
            if len(jobs) == 0:
                self._event.wait(params.wait_period_seconds)

            for job in jobs:
                self._process(job)

    def _process(self, job: ExternalWorkerAcquireJobResponse) -> None:
        try:
            result = self._params.callback_handler(job, WorkerResultBuilder(job))
            if result is not None:
                result.execute(self._rest_client)
            else:
                self._rest_client.complete_job(job.id)
        except Exception as e:
            print("An error occurred during job execution " + job.id, file=sys.stderr)
            print(e, file=sys.stderr)
            self._rest_client.fail_job(job.id, e.__str__())
