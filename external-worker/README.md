# Flowable External Worker Library for Python


[License:
![license](https://img.shields.io/hexpm/l/plug.svg)](https://github.com/flowable/flowable-external-client-python/blob/main/LICENSE)

![Flowable Actions CI](https://github.com/flowable/flowable-external-client-python/actions/workflows/main.yml/badge.svg?branch=main)

An _External Worker Task_ in BPMN or CMMN is a task where the custom logic of that task is executed externally to Flowable, i.e. on another server.
When the process or case engine arrives at such a task, it will create an **external job**, which is exposed over the REST API.
Through this REST API, the job can be acquired and locked.
Once locked, the custom logic is responsible for signalling over REST that the work is done and the process or case can continue.

This project makes implementing such custom logic in Python easy by not having the worry about the low-level details of the REST API and focus on the actual custom business logic.
Integrations for other languages are available, too.

## Authentication

The different ways to authenticate are explained in the [documentation of the underlying requests HTTP library which is used to connect to Flowable](https://requests.readthedocs.io/en/latest/user/authentication/).
The `ExternalWorkerClient` accepts as a parameter `auth` an implementation of `requests.auth.AuthBase`.
There are default implementations for example for basic authentication e.g. `HTTPBasicAuth("admin", "test")`.
Flowable offers a bearer token implementation `FlowableCloudToken` which allows to specify an access token to the Flowable Cloud offering.

## Installation

To install the external worker library, execute the following command:

```
pip install flowable.external-worker-client
```

## Sample

### Cloud

The usage with Flowable Cloud is simpler, since everything is pre-configured.
However, it's required to either use the user credentials or to pre-configure a personal access token.

```python
from flowable.external_worker_client import ExternalWorkerClient
from flowable.external_worker_client.cloud_token import FlowableCloudToken

client = ExternalWorkerClient(auth=FlowableCloudToken("<personal-access-token>"))

def my_callback(job, worker_result_builder):
    print('Executed job: ' + job.id)
    return worker_result_builder.success()

subscription = client.subscribe('myTopic', my_callback)
```

### Local

The following is an example how you can connect to a Flowable instance running at `http://localhost:8090` and process all messages retrieved on the topic `myTopic`:

```python
from flowable.external_worker_client import ExternalWorkerClient
from requests.auth import HTTPBasicAuth

client = ExternalWorkerClient('http://localhost:8090/flowable-work', auth=HTTPBasicAuth("admin", "test"))

def my_callback(job, worker_result_builder):
    print('Executed job: ' + job.id)
    return worker_result_builder.success()

subscription = client.subscribe('myTopic', my_callback)
```

## Concurrency

By default a subscription runs a single consumer, processing one job at a time.
Pass `concurrency` to run more:

```python
subscription = client.subscribe('myTopic', my_callback, concurrency=4)
```

Each consumer polls and locks its own jobs, so no coordination between them is
needed: the engine's acquire-and-lock is what keeps two consumers from getting the
same job. That is also how you scale across several worker processes or machines.

Jobs within one acquired batch are processed one after another by the consumer that
acquired them, so raise `concurrency` rather than `number_of_tasks` to work on more
jobs at once. `number_of_tasks` only controls how many jobs are fetched per round
trip.

Consumers are threads, which gives real parallelism for callbacks that wait on
something — a REST call, a database, a subprocess — because waiting releases the
GIL. A callback that is busy computing in Python will not speed up; use separate
worker processes for that.

**Your callback is called from several threads at once.** Keep its state inside the
call, or guard anything shared.

Each consumer gets its own REST client, because a `requests` Session is not
documented as safe to share between threads. A `customize_session` hook therefore
runs once per consumer: harmless for setting headers, but worth knowing if it
fetches a token or mounts a stateful adapter. A single consumer builds one client,
as before.

### Polling

`wait_period_seconds` applies **only** when an acquire returned no jobs. While jobs
keep coming back, consumers poll again straight away, so a backlog is worked
through at full speed.

Note that a job's lock starts when its batch is acquired, not when the consumer
reaches it. Keep `number_of_tasks` × your slowest callback comfortably below
`lock_duration`, or the last jobs of a batch can have their lock expire and be
handed to another worker while you are still working on them.

## Stopping

```python
subscription.unsubscribe(timeout=30)   # ask to stop, then wait
subscription.stop()                    # ask to stop, return immediately
subscription.is_running()              # whether any consumer is still running
```

`unsubscribe` returns whether every consumer stopped. A `False` means at least one
is still running and may still be posting a result, so shutting the process down at
that point would cut it off. Without a timeout it waits however long it takes.

`timeout` is the budget for the whole subscription rather than for each consumer,
and consumers spend it. Rather than abandoning a batch they already hold, they
keep working through it while the budget lasts; without a timeout they finish the
batch. Whatever is left when the budget runs out stays locked until `lock_duration`
expires, and the engine then hands those jobs to another worker.

`stop()` has no budget, so consumers finish the job they are on and return,
leaving the rest of the batch locked. Calling `unsubscribe` after `stop` only
waits — it does not undo the decision to stop promptly.

Consumers stop between jobs, never part-way through one, so a result is always
reported for a job that was started.

An HTTP request already in flight is not cancelled, so a consumer waiting on an
unresponsive engine only returns once the request times out. That timeout defaults
to 30 seconds and can be changed with `ExternalWorkerClient(..., timeout=...)`.
Allow for it when choosing an `unsubscribe` timeout.

## Error Reporting

A subscription keeps running when it cannot acquire jobs or cannot report a
result. Pass `on_error` to find out when that happens:

```python
from flowable.external_worker_client import ExternalWorkerClient, FlowableRestException

def on_error(subscription, error, job):
    print('worker problem:', error)
    if isinstance(error, FlowableRestException) and error.status_code == 401:
        # Not going to clear on its own. Use stop(), not unsubscribe(): this runs
        # on a consumer thread, and joining the thread you are on is an error.
        subscription.stop()

subscription = client.subscribe('myTopic', my_callback, on_error=on_error)
```

`job` is `None` when the failure was not tied to one job, such as a failed acquire.
`FlowableRestException` carries `status_code` and `content` so a handler can tell
one failure from another.

A result the engine did not accept is the one worth watching, and what you can
safely do about it depends on how the attempt failed:

- **`FlowableRestException` with a 4xx `status_code`** — the engine declined the
  result rather than failing on it, so it was definitely not applied. The job stays
  locked until `lock_duration` expires and is then handed to another worker, which
  will do the work a second time. `job.id` is there so you can record it.
- **`FlowableRestException` with a 5xx `status_code`** — the engine failed, which it
  may have done *after* applying the result. The outcome is unknown.
- **Any other exception**, such as a connection error or a timeout — the request did
  not complete, so the result may have been applied with only the response lost. The
  outcome is unknown.

In the last two cases, check the job's state before compensating. Treating them as
refusals risks acting a second time on work that in fact succeeded.

Without `on_error` these problems are printed to stderr. A callback that raises is
caught, so it cannot stop the consumer. The subscription does not retry a result
the engine refused.

It does, however, fail the job when the result will never be accepted: a 400,
meaning the engine read the result and refused its content, or a failure before
anything was sent, such as a value that cannot be serialised or a callback
returning something that is not a work result. Those use up a retry, so a job
that cannot succeed is eventually given up on rather than coming back every time
its lock expires.

Nothing else is failed. A 401, 403, 404 or 409 would refuse the failure for the
same reason it refused the result, and for a 5xx, a dropped connection, or an
error raised once the request was already on its way, the engine may have applied
the result — failing the job would then undo work that succeeded.

Whether anything was sent is counted by the client rather than inferred from the
error, because the error cannot tell you: a `customize_session` response hook
raising `TypeError` after a job was completed looks exactly like a body that could
not be built.

## Tests

The suite runs from recorded cassettes and a fake engine, so neither needs a
Flowable instance:

```
python -m pytest tests -q
```

Cassettes replay only: a request missing from one fails the test rather than
quietly reaching a real engine. Set `VCR_RECORD` to record, for example
`VCR_RECORD=all` to re-record every interaction.

`tests/test_live.py` runs against a real engine instead, and is skipped unless
`FLOWABLE_LIVE` is set. It needs the `externalWorkerDemo` and `rpaframeworkDemo`
processes deployed:

```
FLOWABLE_LIVE=1 FLOWABLE_URL=http://localhost:8090 python -m pytest tests/test_live.py -v -s
```

It covers what a fake engine cannot: that acquire-and-lock really does keep
consumers off each other's jobs, and that work happens in parallel. With twelve
jobs, `concurrency=4` and a one second callback it finishes in about three and a
half seconds rather than twelve, with four callbacks running at once. The polling
interval is deliberately set to 30 seconds there, so finishing quickly is itself
proof that consumers poll again straight away while jobs remain.
