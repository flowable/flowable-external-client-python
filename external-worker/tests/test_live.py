"""Tests against a real Flowable engine. Skipped unless FLOWABLE_LIVE is set.

    FLOWABLE_LIVE=1 python -m pytest tests/test_live.py -v

Needs the externalWorkerDemo and rpaframeworkDemo processes deployed. Unlike the
fake engine tests, these prove that acquire-and-lock really does keep consumers
off each other's jobs, and that work actually happens in parallel.
"""
import threading
import time
import unittest

import requests

from flowable.external_worker_client import ExternalWorkerClient, FlowableRestException
from tests.live_helpers import (
    AUTH,
    BASE_URL,
    delete_process,
    executed_activity_ids,
    is_finished,
    latest_definition_id,
    live_enabled,
    start_process,
    variable,
)

TOPIC = 'testing'
RPA_TOPIC = 'rpaTopic'


def wait_until(predicate, timeout=120.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


@unittest.skipUnless(live_enabled(), 'set FLOWABLE_LIVE=1 to run against a real engine')
class LiveTest(unittest.TestCase):

    def setUp(self):
        self.client = ExternalWorkerClient(BASE_URL, worker_id='live-test-worker', auth=AUTH)
        self.started = []

    def tearDown(self):
        for pid in self.started:
            delete_process(pid)

    def _start(self, key, count=1):
        definition_id = latest_definition_id(key)
        ids = [start_process(definition_id) for _ in range(count)]
        self.started.extend(ids)
        return ids

    def test_jobs_are_processed_in_parallel(self):
        """The headline claim: concurrency really does work on jobs at once."""
        job_count, concurrency, handler_seconds = 12, 4, 1.0
        wanted = set(self._start('externalWorkerDemo', job_count))

        seen = {}
        in_flight = {'now': 0, 'max': 0}
        lock = threading.Lock()
        done = threading.Event()

        def handler(job, builder):
            with lock:
                in_flight['now'] += 1
                in_flight['max'] = max(in_flight['max'], in_flight['now'])
            time.sleep(handler_seconds)
            with lock:
                in_flight['now'] -= 1
                if job.process_instance_id in wanted:
                    seen[job.id] = seen.get(job.id, 0) + 1
                    if len(seen) == job_count:
                        done.set()
            return builder.success().variable_boolean('approved', True)

        start = time.monotonic()
        # A long wait period proves consumers poll again straight away while jobs
        # remain: otherwise this could not finish inside the timeout.
        subscription = self.client.subscribe(
            TOPIC, handler, wait_period_seconds=30, concurrency=concurrency, lock_duration='PT5M')
        try:
            self.assertTrue(done.wait(120), 'only %d of %d jobs were handled' % (len(seen), job_count))
            elapsed = time.monotonic() - start
        finally:
            subscription.unsubscribe(30)
        shutdown = time.monotonic() - start - elapsed

        sequential = job_count * handler_seconds
        self.assertLess(elapsed, sequential,
                        'took %.2fs; sequential would be ~%.0fs, so nothing ran in parallel' % (elapsed, sequential))
        self.assertGreaterEqual(in_flight['max'], 2, 'jobs were processed one at a time')
        self.assertTrue(all(n == 1 for n in seen.values()), 'a job was handled more than once: %r' % seen)

        self.assertTrue(wait_until(lambda: all(is_finished(pid) for pid in wanted)))
        for pid in wanted:
            self.assertIn('endApproved', executed_activity_ids(pid))

        print('\n%d jobs, concurrency=%d, %.0fs handler: elapsed %.2fs (sequential ~%.0fs), '
              'max in flight %d, shutdown %.2fs'
              % (job_count, concurrency, handler_seconds, elapsed, sequential, in_flight['max'], shutdown))

    def test_result_variables_drive_the_gateway(self):
        """A completion with approved=False should take the default branch."""
        pid = self._start('externalWorkerDemo')[0]
        handled = threading.Event()

        def handler(job, builder):
            if job.process_instance_id != pid:
                return builder.success()
            handled.set()
            return builder.success().variable_boolean('approved', False)

        subscription = self.client.subscribe(TOPIC, handler, wait_period_seconds=5)
        try:
            self.assertTrue(handled.wait(60))
        finally:
            subscription.unsubscribe(30)

        self.assertTrue(wait_until(lambda: is_finished(pid)))
        self.assertIn('endReferred', executed_activity_ids(pid))
        self.assertEqual(False, variable(pid, 'approved').get('value'))

    def test_bpmn_error_reaches_the_boundary_event(self):
        pid = self._start('externalWorkerDemo')[0]
        handled = threading.Event()

        def handler(job, builder):
            if job.process_instance_id != pid:
                return builder.success()
            handled.set()
            return builder.bpmn_error().error_code('DEMO_ERROR')

        subscription = self.client.subscribe(TOPIC, handler, wait_period_seconds=5)
        try:
            self.assertTrue(handled.wait(60))
        finally:
            subscription.unsubscribe(30)

        self.assertTrue(wait_until(lambda: is_finished(pid)))
        self.assertIn('endError', executed_activity_ids(pid))

    def test_all_consumers_use_the_configured_worker_id(self):
        """A job has to be completed with the id that locked it."""
        pids = set(self._start('externalWorkerDemo', 4))
        owners = set()
        done = threading.Event()
        lock = threading.Lock()
        handled = set()

        def handler(job, builder):
            if job.process_instance_id in pids:
                with lock:
                    owners.add(job.lock_owner)
                    handled.add(job.id)
                    if len(handled) == 4:
                        done.set()
            return builder.success().variable_boolean('approved', True)

        subscription = self.client.subscribe(TOPIC, handler, wait_period_seconds=30, concurrency=4)
        try:
            self.assertTrue(done.wait(60))
        finally:
            subscription.unsubscribe(30)

        self.assertEqual({'live-test-worker'}, owners)
        self.assertTrue(wait_until(lambda: all(is_finished(pid) for pid in pids)))

    def test_unsubscribe_is_prompt_when_idle(self):
        """Nothing to do, long polling interval: stopping should still be quick."""
        subscription = self.client.subscribe(
            'a-topic-with-no-jobs', lambda job, builder: None, wait_period_seconds=30, concurrency=3)
        time.sleep(1)

        start = time.monotonic()
        subscription.unsubscribe(30)
        took = time.monotonic() - start

        self.assertLess(took, 5, 'unsubscribe waited out the polling interval (%.1fs)' % took)
        self.assertFalse(subscription.is_running())

    def test_bad_credentials_are_reported_and_the_consumer_survives(self):
        from requests.auth import HTTPBasicAuth
        client = ExternalWorkerClient(BASE_URL, worker_id='live-test-worker',
                                      auth=HTTPBasicAuth('admin', 'definitely-wrong'))
        errors = []
        subscription = client.subscribe(
            TOPIC, lambda job, builder: None, wait_period_seconds=0.5,
            on_error=lambda sub, error, job: errors.append((error, job)))
        try:
            self.assertTrue(wait_until(lambda: len(errors) >= 2, timeout=30))
            self.assertTrue(subscription.is_running(), 'the consumer thread died on a bad status')
        finally:
            subscription.unsubscribe(30)

        error, job = errors[0]
        self.assertIsInstance(error, FlowableRestException)
        self.assertIn(error.status_code, (401, 403))
        self.assertIsNone(job)
        print('\nbad credentials reported as: %s' % error)

    def test_a_result_the_engine_refuses_uses_up_a_retry(self):
        """The whole point of failing on a 400: the job must not come back for ever.

        A callback that sends an unusable variable is refused with a 400 every
        time, so unless the client fails the job its lock simply expires and the
        same job returns with its retries untouched.
        """
        pid = self._start('externalWorkerDemo')[0]
        handled = threading.Event()
        errors = []

        def handler(job, builder):
            if job.process_instance_id != pid:
                return builder.success()
            handled.set()
            # 'integer' with a non-numeric value: the engine cannot convert it.
            return builder.success().variable_int('bad', 'not-a-number')

        subscription = self.client.subscribe(
            TOPIC, handler, wait_period_seconds=1, lock_duration='PT5M',
            on_error=lambda sub, error, job: errors.append(error))
        try:
            self.assertTrue(handled.wait(60))
            self.assertTrue(wait_until(lambda: len(errors) >= 1, timeout=30))
        finally:
            subscription.unsubscribe(30)

        self.assertIsInstance(errors[0], FlowableRestException)
        self.assertEqual(400, errors[0].status_code)

        # The job should have been failed, which both releases the lock and
        # spends a retry, so a job that can never succeed is eventually given up.
        job = requests.get(BASE_URL + '/external-job-api/jobs',
                           params={'processInstanceId': pid}, auth=AUTH, timeout=30).json()
        data = job.get('data') or []
        self.assertTrue(data, 'the job disappeared')
        self.assertLess(data[0]['retries'], 3, 'the refused result did not use up a retry')
        self.assertIsNone(data[0].get('lockOwner'), 'the job should no longer be locked')
        print('\n refused result -> retries now %s, lock released' % data[0]['retries'])

    def test_rpaframework_subscribe_shape_still_works(self):
        """The call rpaframework makes: two positional arguments, nothing else."""
        pid = self._start('rpaframeworkDemo')[0]
        handled = threading.Event()

        def handle_task(job, worker_result_builder):
            if job.process_instance_id != pid:
                return worker_result_builder.success()
            handled.set()
            return worker_result_builder.success().variable_int('temperature', 21)

        # rpaframework passes two positional arguments and nothing else; the
        # wait period is only shortened here so the test does not sit out the
        # 30s default if its first poll races the job being created.
        subscription = self.client.subscribe(RPA_TOPIC, handle_task, wait_period_seconds=2)
        try:
            self.assertTrue(handled.wait(90))
        finally:
            subscription.unsubscribe(30)

        self.assertEqual(1, len(subscription.threads), 'the default must stay at one consumer')
        self.assertTrue(wait_until(lambda: is_finished(pid)))
        self.assertIn('end', executed_activity_ids(pid))


if __name__ == '__main__':
    unittest.main()
