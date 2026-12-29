from flowable.external_worker_client.external_worker_acquire_job_response import ExternalWorkerAcquireJobResponse
from flowable.external_worker_client.worker_result import (
    WorkerResultBpmnError,
    WorkerResultCmmnTerminate,
    WorkerResultFailure,
    WorkerResultSuccess,
)


class WorkerResultBuilder(object):
    """Builds the result a callback handler returns for a single job."""

    def __init__(self, job: ExternalWorkerAcquireJobResponse):
        self._job = job

    def success(self) -> WorkerResultSuccess:
        return WorkerResultSuccess(self._job)

    def failure(self) -> WorkerResultFailure:
        return WorkerResultFailure(self._job)

    def cmmn_terminate(self) -> WorkerResultCmmnTerminate:
        return WorkerResultCmmnTerminate(self._job)

    def bpmn_error(self) -> WorkerResultBpmnError:
        return WorkerResultBpmnError(self._job)
