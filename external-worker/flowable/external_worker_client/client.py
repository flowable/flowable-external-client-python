import threading
from os import getpid
from socket import gethostname
from typing import Callable

from requests import Session
from requests.auth import AuthBase

from flowable.external_worker_client.consumer import CallbackHandlerType, Consumer, ErrorHandlerType, SubscriptionParams
from flowable.external_worker_client.restclient import DEFAULT_TIMEOUT_SECONDS, FlowableExternalWorkerRestClient
from flowable.external_worker_client.subscription import ExternalWorkerSubscription


class ExternalWorkerClient(object):
    """Connects to Flowable and subscribes to external worker topics."""

    def __init__(
            self,
            flowable_host: str = "https://trial.flowable.com/work",
            worker_id: str = None,
            auth: AuthBase = None,
            customize_session: Callable[[Session], None] = lambda session: None,
            timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> None:
        self._flowable_host = flowable_host
        self._worker_id = worker_id or gethostname() + '-' + str(getpid())
        self._auth = auth
        self._customize_session = customize_session
        self._timeout = timeout
        self._lazy_rest_client = None

    @property
    def _restClient(self) -> FlowableExternalWorkerRestClient:
        """A client for this object's own use, built on first use.

        Consumers never share it: each builds its own, because a requests
        Session is not documented as safe to use from several threads. Building
        it lazily keeps a subscription that never touches this from running
        customize_session an extra time.
        """
        if self._lazy_rest_client is None:
            self._lazy_rest_client = self._new_rest_client()
        return self._lazy_rest_client

    def _new_rest_client(self) -> FlowableExternalWorkerRestClient:
        """Build a REST client for one consumer.

        Every consumer gets its own because a requests Session is not documented
        as safe to share between threads, and Flowable sets cookies (XSRF-TOKEN),
        so consumers would be mutating one cookie jar. They all use the same
        worker id: the id identifies this worker to the engine, and a job has to
        be completed with the id that locked it.
        """
        return FlowableExternalWorkerRestClient(
            flowable_host=self._flowable_host,
            worker_id=self._worker_id,
            auth=self._auth,
            customize_session=self._customize_session,
            timeout=self._timeout
        )

    def subscribe(
            self,
            topic,
            callback_handler: CallbackHandlerType,
            lock_duration: str = "PT1M",
            number_of_retries: int = 5,
            scope_type: str = None,
            wait_period_seconds: int = 30,
            number_of_tasks: int = 1,
            concurrency: int = 1,
            on_error: ErrorHandlerType = None
    ) -> ExternalWorkerSubscription:
        """Subscribe to a topic and start processing its jobs.

        ``concurrency`` is the number of consumers to run. Each one polls and
        locks its own jobs, so no coordination between them is needed: the
        engine's acquire-and-lock is what keeps two consumers from getting the
        same job. Jobs within one acquired batch are processed one after another
        by the consumer that acquired them, so raise ``concurrency`` rather than
        ``number_of_tasks`` to work on more jobs at once.

        ``wait_period_seconds`` applies only when an acquire returned no jobs.
        While jobs keep coming back, consumers poll again straight away, so a
        backlog is worked through at full speed.

        Each consumer gets its own REST client, because a requests Session is
        not documented as safe to share between threads. A ``customize_session``
        hook therefore runs once per consumer: harmless for setting headers, but
        worth knowing if it fetches a token or mounts a stateful adapter.

        ``on_error`` is called as ``on_error(subscription, error, job)`` when
        jobs cannot be acquired or when a result cannot be reported to the
        engine. ``job`` is None for failures not tied to one job. Without it,
        these are printed to stderr. A result the engine did not accept matters:
        the job stays locked until its lock expires, after which another worker
        runs it again.
        """
        if concurrency < 1:
            raise ValueError('concurrency must be at least 1')

        params = SubscriptionParams(
            topic=topic,
            callback_handler=callback_handler,
            lock_duration=lock_duration,
            number_of_retries=number_of_retries,
            scope_type=scope_type,
            wait_period_seconds=wait_period_seconds,
            number_of_tasks=number_of_tasks,
            concurrency=concurrency,
            on_error=on_error,
        )

        event = threading.Event()
        # A client each: sharing one Session between threads is what this
        # avoids, and sharing the client's own would leak across subscriptions.
        consumers = [
            Consumer(params, self._new_rest_client(), event, index=i + 1)
            for i in range(concurrency)
        ]
        threads = [
            threading.Thread(target=consumer.run, name='flowable-worker-%s-%d' % (topic, i + 1))
            for i, consumer in enumerate(consumers)
        ]

        subscription = ExternalWorkerSubscription(threads, event)
        for consumer in consumers:
            consumer.attach(subscription)
        for thread in threads:
            thread.start()
        return subscription
