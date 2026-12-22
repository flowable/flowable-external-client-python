import threading
from os import getpid
from socket import gethostname
from typing import Callable

from requests import Session
from requests.auth import AuthBase

from flowable.external_worker_client.consumer import CallbackHandlerType, Consumer, SubscriptionParams
from flowable.external_worker_client.restclient import FlowableExternalWorkerRestClient
from flowable.external_worker_client.subscription import ExternalWorkerSubscription


class ExternalWorkerClient(object):
    """Connects to Flowable and subscribes to external worker topics."""

    def __init__(
            self,
            flowable_host: str = "https://trial.flowable.com/work",
            worker_id: str = None,
            auth: AuthBase = None,
            customize_session: Callable[[Session], None] = lambda session: None
    ) -> None:
        self._restClient = FlowableExternalWorkerRestClient(
            flowable_host=flowable_host,
            worker_id=worker_id or gethostname() + '-' + str(getpid()),
            auth=auth,
            customize_session=customize_session
        )

    def subscribe(
            self,
            topic,
            callback_handler: CallbackHandlerType,
            lock_duration: str = "PT1M",
            number_of_retries: int = 5,
            scope_type: str = None,
            wait_period_seconds: int = 30,
            number_of_tasks: int = 1
    ) -> ExternalWorkerSubscription:
        params = SubscriptionParams(
            topic=topic,
            callback_handler=callback_handler,
            lock_duration=lock_duration,
            number_of_retries=number_of_retries,
            scope_type=scope_type,
            wait_period_seconds=wait_period_seconds,
            number_of_tasks=number_of_tasks,
        )

        event = threading.Event()
        consumer = Consumer(params, self._restClient, event)
        thread = threading.Thread(target=consumer.run)
        thread.start()
        return ExternalWorkerSubscription(thread, event)
