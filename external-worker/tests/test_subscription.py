"""Subscriber tests against a fake engine. No cassettes, no Flowable instance."""
import threading
import time
import unittest

from flowable.external_worker_client import ExternalWorkerClient, FlowableRestException
from tests.fake_engine import FakeEngine


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class SubscriptionTest(unittest.TestCase):

    def test_jobs_are_processed_in_parallel(self):
        """concurrency raises how many jobs are worked on at once."""
        with FakeEngine() as engine:
            engine.queue_jobs(*['JOB-%d' % i for i in range(8)])
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')

            in_flight = {'now': 0, 'max': 0}
            lock = threading.Lock()

            def handler(job, builder):
                with lock:
                    in_flight['now'] += 1
                    in_flight['max'] = max(in_flight['max'], in_flight['now'])
                time.sleep(0.2)
                with lock:
                    in_flight['now'] -= 1
                return None

            # A long wait period proves consumers poll again immediately while
            # jobs remain: otherwise this could not finish inside the timeout.
            subscription = client.subscribe('t', handler, wait_period_seconds=30, concurrency=4)
            try:
                self.assertTrue(wait_until(lambda: len(engine.completed_job_ids()) == 8))
            finally:
                subscription.unsubscribe(5)

            self.assertGreaterEqual(in_flight['max'], 2, 'jobs were processed one at a time')
            self.assertEqual(8, len(set(engine.completed_job_ids())), 'a job was processed twice')

    def test_all_consumers_share_one_worker_id(self):
        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1', 'JOB-2', 'JOB-3', 'JOB-4')
            client = ExternalWorkerClient(engine.url, worker_id='shared-worker')
            subscription = client.subscribe('t', lambda job, builder: None, wait_period_seconds=30, concurrency=4)
            try:
                self.assertTrue(wait_until(lambda: len(engine.completed_job_ids()) == 4))
            finally:
                subscription.unsubscribe(5)
            self.assertEqual({'shared-worker'}, engine.worker_ids_used())

    def test_failed_acquire_does_not_kill_the_consumer(self):
        """A consumer that dies leaves the subscription quietly short of a worker."""
        with FakeEngine(acquire_status=401) as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            seen = []
            subscription = client.subscribe(
                't', lambda job, builder: None,
                wait_period_seconds=0.05,
                on_error=lambda sub, error, job: seen.append((error, job)),
            )
            try:
                self.assertTrue(wait_until(lambda: len(seen) >= 2))
                self.assertTrue(subscription.is_running(), 'the consumer thread died')
            finally:
                subscription.unsubscribe(5)

            error, job = seen[0]
            self.assertIsInstance(error, FlowableRestException)
            self.assertEqual(401, error.status_code)
            self.assertIsNone(job, 'an acquire failure is not tied to one job')

    def test_refused_result_is_reported_with_its_job(self):
        """A refused result leaves the job locked, so the caller needs to know."""
        with FakeEngine(result_status=409) as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            seen = []
            subscription = client.subscribe(
                't', lambda job, builder: None,
                wait_period_seconds=0.05,
                on_error=lambda sub, error, job: seen.append((error, job)),
            )
            try:
                self.assertTrue(wait_until(lambda: len(seen) >= 1))
            finally:
                subscription.unsubscribe(5)

            error, job = seen[0]
            self.assertIsInstance(error, FlowableRestException)
            self.assertEqual(409, error.status_code)
            self.assertIsNotNone(job, 'the job is needed to reconcile it')
            self.assertEqual('JOB-1', job.id)

    def test_refused_result_is_not_followed_by_fail_job(self):
        """Failing a job whose result was just refused would fail the same way."""
        with FakeEngine(result_status=409) as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            seen = []
            subscription = client.subscribe(
                't', lambda job, builder: None,
                wait_period_seconds=0.05,
                on_error=lambda sub, error, job: seen.append(error),
            )
            try:
                self.assertTrue(wait_until(lambda: len(seen) >= 1))
            finally:
                subscription.unsubscribe(5)

            paths = [r['path'] for r in engine.result_requests]
            self.assertTrue(all(not p.endswith('/fail') for p in paths), paths)

    def test_handler_exception_fails_the_job(self):
        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')

            def handler(job, builder):
                raise ValueError('handler blew up')

            subscription = client.subscribe('t', handler, wait_period_seconds=30)
            try:
                self.assertTrue(wait_until(
                    lambda: any(r['path'].endswith('/fail') for r in engine.result_requests)))
            finally:
                subscription.unsubscribe(5)

    def test_unsubscribe_is_not_delayed_by_the_wait_period(self):
        """Waiting on the event rather than sleeping makes stopping immediate."""
        with FakeEngine() as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            subscription = client.subscribe('t', lambda job, builder: None, wait_period_seconds=30, concurrency=3)
            self.assertTrue(wait_until(lambda: len(engine.acquire_requests) >= 3))

            start = time.monotonic()
            subscription.unsubscribe(10)
            took = time.monotonic() - start

            self.assertLess(took, 2.0, 'unsubscribe waited out the 30s polling interval')
            self.assertFalse(subscription.is_running())

    def test_stop_from_on_error_does_not_deadlock(self):
        """unsubscribe from a consumer thread would join the thread it runs on."""
        with FakeEngine(acquire_status=401) as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            stopped = threading.Event()

            def on_error(sub, error, job):
                sub.stop()
                stopped.set()

            subscription = client.subscribe(
                't', lambda job, builder: None, wait_period_seconds=0.05, concurrency=2, on_error=on_error)
            try:
                self.assertTrue(stopped.wait(5))
                self.assertTrue(wait_until(lambda: not subscription.is_running()))
            finally:
                subscription.unsubscribe(5)

    def test_on_error_exception_does_not_kill_the_consumer(self):
        with FakeEngine(acquire_status=500) as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            calls = []

            def on_error(sub, error, job):
                calls.append(error)
                raise RuntimeError('callback blew up')

            subscription = client.subscribe(
                't', lambda job, builder: None, wait_period_seconds=0.05, on_error=on_error)
            try:
                self.assertTrue(wait_until(lambda: len(calls) >= 2))
                self.assertTrue(subscription.is_running())
            finally:
                subscription.unsubscribe(5)

    def test_batch_is_processed_sequentially_by_one_consumer(self):
        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1', 'JOB-2', 'JOB-3', batch=True)
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')

            overlap = {'now': 0, 'max': 0}
            lock = threading.Lock()

            def handler(job, builder):
                with lock:
                    overlap['now'] += 1
                    overlap['max'] = max(overlap['max'], overlap['now'])
                time.sleep(0.05)
                with lock:
                    overlap['now'] -= 1
                return None

            subscription = client.subscribe(
                't', handler, wait_period_seconds=30, number_of_tasks=3, concurrency=1)
            try:
                self.assertTrue(wait_until(lambda: len(engine.completed_job_ids()) == 3))
            finally:
                subscription.unsubscribe(5)

            self.assertEqual(1, overlap['max'], 'a batch must be processed one job at a time')

    def test_thread_attribute_still_works(self):
        """Kept for callers written against single-consumer subscriptions."""
        with FakeEngine() as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            subscription = client.subscribe('t', lambda job, builder: None, wait_period_seconds=0.05)
            try:
                self.assertIs(subscription.thread, subscription.threads[0])
                self.assertTrue(isinstance(subscription.thread, threading.Thread))
            finally:
                subscription.unsubscribe(5)

    def test_concurrency_must_be_positive(self):
        with FakeEngine() as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            with self.assertRaises(ValueError):
                client.subscribe('t', lambda job, builder: None, concurrency=0)


if __name__ == '__main__':
    unittest.main()


class UnsubscribeReportingTest(unittest.TestCase):

    def test_unsubscribe_reports_when_consumers_are_still_running(self):
        """A caller that shuts down on a timeout could cut off a result post."""
        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            started = threading.Event()

            def slow_handler(job, builder):
                started.set()
                time.sleep(3)
                return None

            subscription = client.subscribe('t', slow_handler, wait_period_seconds=30)
            self.assertTrue(started.wait(5))

            stopped = subscription.unsubscribe(0.5)
            self.assertFalse(stopped, 'unsubscribe said it had stopped while a job was still running')
            self.assertTrue(subscription.is_running())

            self.assertTrue(subscription.unsubscribe(10), 'the consumer never finished')
            self.assertFalse(subscription.is_running())

    def test_unsubscribe_reports_success_when_consumers_stop(self):
        with FakeEngine() as engine:
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            subscription = client.subscribe('t', lambda job, b: None, wait_period_seconds=30, concurrency=3)
            self.assertTrue(wait_until(lambda: len(engine.acquire_requests) >= 3))
            self.assertTrue(subscription.unsubscribe(10))


class ResultOutcomeTest(unittest.TestCase):
    """A caller has to tell a refused result from one whose outcome is unknown."""

    def _first_error(self, result_status):
        with FakeEngine(result_status=result_status) as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            errors = []
            subscription = client.subscribe(
                't', lambda job, b: None, wait_period_seconds=0.05,
                on_error=lambda sub, error, job: errors.append(error))
            try:
                self.assertTrue(wait_until(lambda: len(errors) >= 1))
            finally:
                subscription.unsubscribe(5)
            return errors[0]

    def test_client_error_is_a_definite_rejection(self):
        for status in (400, 401, 409):
            error = self._first_error(status)
            self.assertIsInstance(error, FlowableRestException)
            self.assertEqual(status, error.status_code)
            self.assertLess(error.status_code, 500,
                            'a 4xx means the engine declined the result, not that it failed')

    def test_server_error_leaves_the_outcome_unknown(self):
        """A 5xx says the engine failed, which it may have done after applying."""
        for status in (500, 503):
            error = self._first_error(status)
            self.assertIsInstance(error, FlowableRestException)
            self.assertGreaterEqual(error.status_code, 500)

    def test_lost_result_response_is_not_a_rest_exception(self):
        """The engine takes the result but the answer never arrives.

        It may have applied it, so this has to be distinguishable from a refusal
        and has to name the job, or a caller cannot check what became of it.
        """
        with FakeEngine(drop_result_response=True) as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker', timeout=2)
            seen = []
            subscription = client.subscribe(
                't', lambda job, b: None, wait_period_seconds=0.05,
                on_error=lambda sub, error, job: seen.append((error, job)))
            try:
                self.assertTrue(wait_until(lambda: len(seen) >= 1, timeout=15))
            finally:
                subscription.unsubscribe(5)

            # The result did reach the engine; only the answer was lost.
            self.assertTrue(any(r['path'].endswith('/complete') for r in engine.result_requests),
                            'the completion never reached the engine, so this is not a lost response')

            error, job = seen[0]
            self.assertNotIsInstance(error, FlowableRestException,
                                     'a lost response must be distinguishable from a refusal')
            self.assertIsNotNone(job, 'the job is needed to check what became of it')
            self.assertEqual('JOB-1', job.id)


class ResultFailureTest(unittest.TestCase):
    """A result the engine will never accept has to use up a retry.

    Otherwise the lock expires, the job comes back, it fails the same way, and
    that repeats for ever without the retry count ever moving.
    """

    def _run(self, result_status=204, handler=None, status_by_operation=None):
        with FakeEngine(result_status=result_status,
                        status_by_operation=status_by_operation) as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            errors = []
            subscription = client.subscribe(
                't', handler or (lambda job, b: None), wait_period_seconds=0.05,
                on_error=lambda sub, error, job: errors.append(error))
            try:
                self.assertTrue(wait_until(lambda: len(errors) >= 1))
                # give any follow-up fail post time to land
                wait_until(lambda: any(r['path'].endswith('/fail') for r in engine.result_requests),
                           timeout=2)
            finally:
                subscription.unsubscribe(5)
            return errors[0], engine

    def test_bad_request_fails_the_job(self):
        """A 400 means the engine read the result and refused it.

        The engine accepts the failure that follows, which is what uses up a
        retry; a refused failure would leave the job coming back for ever.
        """
        error, engine = self._run(status_by_operation={'complete': 400, 'fail': 204})
        self.assertEqual(1, len(engine.accepted('fail')),
                         'the failure must be accepted, or no retry is used up')

    def test_conflict_does_not_fail_the_job(self):
        """A 409 means someone else holds the lock; failing it would be refused too."""
        error, engine = self._run(status_by_operation={'complete': 409, 'fail': 204})
        self.assertEqual([], [r for r in engine.result_requests if r['path'].endswith('/fail')],
                         'no failure should even be attempted')

    def test_server_error_does_not_fail_the_job(self):
        """A 5xx may have been applied; failing the job could undo real work."""
        error, engine = self._run(status_by_operation={'complete': 500, 'fail': 204})
        self.assertEqual([], [r for r in engine.result_requests if r['path'].endswith('/fail')],
                         'no failure should even be attempted')

    def test_unserialisable_result_fails_the_job(self):
        """Raised before anything was sent, so the job is still ours."""
        def handler(job, builder):
            return builder.success().variable_json('bad', {1, 2, 3})  # a set is not JSON
        error, engine = self._run(handler=handler)
        self.assertEqual(1, len(engine.accepted('fail')),
                         'nothing reached the engine, so the job must be failed')

    def test_handler_returning_a_non_result_fails_the_job(self):
        error, engine = self._run(handler=lambda job, b: 'not a WorkResult')
        self.assertIsInstance(error, AttributeError)
        self.assertEqual(1, len(engine.accepted('fail')))

    def test_an_on_error_callback_that_sends_does_not_hide_a_pre_send_failure(self):
        """on_error runs between the failure and the decision about it.

        A callback holding this consumer's session - customize_session hands it
        out - can send something of its own. If that moved the count the
        decision reads, a result that never left would look like one that had,
        and the job would go back to the engine with its retries untouched.
        """
        sessions = []

        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(
                engine.url, worker_id='test-worker',
                customize_session=lambda s: sessions.append(s))

            errors = []

            def on_error(sub, error, job):
                errors.append(error)
                # Something of the callback's own, on the consumer's session.
                try:
                    sessions[0].post(engine.url + '/external-job-api/acquire/jobs', json={})
                except Exception:
                    pass

            def handler(job, builder):
                return builder.success().variable_json('bad', {1, 2, 3})  # will not serialise

            subscription = client.subscribe(
                't', handler, wait_period_seconds=0.05, on_error=on_error)
            try:
                self.assertTrue(wait_until(lambda: len(errors) >= 1))
                self.assertTrue(wait_until(
                    lambda: len(engine.accepted('fail')) >= 1, timeout=5))
            finally:
                subscription.unsubscribe(5)

            self.assertEqual(1, len(engine.accepted('fail')),
                             'the result never left, so the job still had to be failed')

    def test_a_response_hook_raising_after_completion_does_not_fail_the_job(self):
        """customize_session can add a response hook, which runs after the post.

        If it raises, the exception looks exactly like one from a body that
        could not be built - same types, opposite meaning - so the job must be
        classified on whether a request went out, not on what was raised.
        """
        def blow_up(response, *args, **kwargs):
            # Only on the completion: the hook also sees the acquire response,
            # and raising there would stop a job ever being picked up.
            if response.request.url.endswith('/complete'):
                raise TypeError('response hook blew up')

        with FakeEngine() as engine:
            engine.queue_jobs('JOB-1')
            client = ExternalWorkerClient(
                engine.url, worker_id='test-worker',
                customize_session=lambda s: s.hooks['response'].append(blow_up))
            errors = []
            subscription = client.subscribe(
                't', lambda job, b: None, wait_period_seconds=0.05,
                on_error=lambda sub, error, job: errors.append(error))
            try:
                self.assertTrue(wait_until(lambda: len(errors) >= 1))
            finally:
                subscription.unsubscribe(5)

            self.assertIsInstance(errors[0], TypeError)
            self.assertEqual(1, len(engine.accepted('complete')),
                             'the completion did reach the engine')
            self.assertEqual([], [r for r in engine.result_requests if r['path'].endswith('/fail')],
                             'the job was completed, so it must not also be failed')

    def test_an_exception_after_a_successful_post_does_not_fail_the_job(self):
        """A result that completes the job and then raises must not be failed.

        The exception type alone does not say whether a request went out, so
        only recognisable failures to build one count.
        """
        class CompletesThenRaises:
            def execute(self, rest_client):
                rest_client.complete_job('JOB-1')
                raise RuntimeError('something after the post')

        error, engine = self._run(handler=lambda job, b: CompletesThenRaises())
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(1, len(engine.accepted('complete')))
        self.assertEqual([], [r for r in engine.result_requests if r['path'].endswith('/fail')],
                         'the job was completed, so it must not also be failed')


class DrainOnShutdownTest(unittest.TestCase):
    """unsubscribe spends its timeout finishing the batch rather than stranding it."""

    def _consume_batch(self, stopper, batch=6, handler_seconds=0.1):
        with FakeEngine() as engine:
            engine.queue_jobs(*['JOB-%d' % i for i in range(batch)], batch=True)
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            started = threading.Event()

            def handler(job, builder):
                started.set()
                time.sleep(handler_seconds)
                return None

            subscription = client.subscribe(
                't', handler, wait_period_seconds=30, number_of_tasks=batch)
            self.assertTrue(started.wait(5))
            stopper(subscription)
            subscription.unsubscribe(10)
            return len(engine.completed_job_ids()), batch

    def test_unsubscribe_finishes_the_batch_when_given_time(self):
        done, batch = self._consume_batch(lambda sub: None)
        self.assertEqual(batch, done, 'jobs were stranded despite a generous timeout')

    def test_unsubscribe_without_a_timeout_finishes_the_batch(self):
        with FakeEngine() as engine:
            engine.queue_jobs(*['JOB-%d' % i for i in range(5)], batch=True)
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            started = threading.Event()

            def handler(job, builder):
                started.set()
                time.sleep(0.05)
                return None

            subscription = client.subscribe('t', handler, wait_period_seconds=30, number_of_tasks=5)
            self.assertTrue(started.wait(5))
            self.assertTrue(subscription.unsubscribe())
            self.assertEqual(5, len(engine.completed_job_ids()))

    def test_stop_cancels_a_drain_already_under_way(self):
        """Something that stops a draining worker is a reason to put the batch down.

        unsubscribe hands out a drain budget; a stop afterwards - typically from
        on_error, because the engine has stopped accepting anything - has to take
        it back rather than find the event already set and do nothing.
        """
        with FakeEngine() as engine:
            engine.queue_jobs(*['JOB-%d' % i for i in range(8)], batch=True)
            client = ExternalWorkerClient(engine.url, worker_id='test-worker')
            started = threading.Event()
            subscription = {}

            def handler(job, builder):
                started.set()
                time.sleep(0.2)
                if subscription:
                    subscription['sub'].stop()
                return None

            sub = client.subscribe('t', handler, wait_period_seconds=30, number_of_tasks=8)
            subscription['sub'] = sub
            self.assertTrue(started.wait(5))

            # A generous budget, then a stop from inside the callback.
            sub.unsubscribe(20)
            self.assertLess(len(engine.completed_job_ids()), 8,
                            'stop() did not take back the drain budget')

    def test_stop_does_not_drain_the_batch(self):
        """stop() has no budget, so it stops at the next job boundary."""
        done, batch = self._consume_batch(lambda sub: sub.stop(), batch=8, handler_seconds=0.2)
        self.assertLess(done, batch, 'stop() should not work through the whole batch')


class CustomizeSessionTest(unittest.TestCase):

    def _hook_calls(self, concurrency):
        calls = []
        with FakeEngine() as engine:
            client = ExternalWorkerClient(engine.url, worker_id='w',
                                          customize_session=lambda s: calls.append(1))
            subscription = client.subscribe('t', lambda j, b: None,
                                            wait_period_seconds=0.05, concurrency=concurrency)
            subscription.unsubscribe(5)
        return len(calls)

    def test_hook_runs_once_per_consumer(self):
        self.assertEqual(1, self._hook_calls(1), 'a single consumer must not build two clients')
        self.assertEqual(4, self._hook_calls(4))
