# Flowable RPA Framework Client

[License:
![license](https://img.shields.io/hexpm/l/plug.svg)](https://github.com/flowable/flowable-external-client-python/blob/main/LICENSE)

![Flowable Actions CI](https://github.com/flowable/flowable-external-client-python/actions/workflows/main.yml/badge.svg?branch=main)

This is a python module to connect a Flowable installation through an external worker with a RPA framework task.
This allows to execute an RPA framework task from a business process with BPMN or a case diagram CMMN.
The application is started with a task definition from RPA framework and connects to an external worker topic.
When using the RPA framework task in Flowable, it is possible to specify a task name.
In the task, the specific task specified will be executed and the result will be sent back to the process.
It is required that the variables in the diagram match exactly the variables inside the RPA framework task.

## Installation

To install the Flowable RPA framework client, execute the following command:

```
pip install flowable.rpaframework-client
```

## Sample

The following [diagram BPMN](docs/rpaframeworkExample.bpmn) illustrates a basic usage of the RPA framework task:

![Simple BPMN diagram with a start event, a RPA Framework task and an end event](docs/rpaframeworkExample.png)

The following example `myTask.robot` can be used as an RPA framework task:
```
*** Settings ***
Library		flowable.rpaframework_client.API

*** Tasks ***
Get weather forecast
    ${city}=		flw input	city
    ${days}=		flw input	days
    ${length}=      Get Length  ${city}
    ${temperature}=     Evaluate    ${days} * ${length}
    flw output		temperature     ${temperature}
```

The RPA Framework worker can be started with the following command:
```sh
python -m flowable.rpaframework_client --flowable-token <your-token> myTopic myTask.robot
```

You can request `<your-token>` at the [Flowable Trial](https://trial.flowable.com/work/) by clicking at the bottom left on your user and go to Settings.
Once in the settings, choose "Access Token" and press the button "New token".
After providing name and the validity, the token is generated and can be set.

Once the module is started and a process instance is created, it will automatically execute the RPA framework action and returns the result to Flowable.
The Python module will keep running until stopped to process potential additional jobs.

## Authentication

Next to the cloud authentication, it's possible to authenticate against other hosts.
The hostname can be specified with `--flowable-host`.

For the authentication there are two possibilities:

1. Providing a bearer token with the `--flowable-token <token>` attribute.
2. Providing basic authentication with `--flowable-username <username>` and `--flowable-password <password>`

## Running Several Robots At Once

By default the client processes one job at a time. The underlying
[external worker client](https://pypi.org/project/flowable.external-worker-client/)
accepts a `concurrency` argument, which this client passes straight through to
`subscribe`:

```python
subscription = client.subscribe(topic, job_handler.handle_task, concurrency=4)
```

Each job already runs in its own process — the handlers shell out through
`subprocess` — so running several at once is safe: there is no shared interpreter
state, output is captured per job, and each job writes to its own `output/`
directory. Waiting on a subprocess also releases the GIL, so threads give real
parallelism here.

The limit is machine resources rather than the client. `concurrency=4` means **four
robot processes running at the same time**, each with the memory and CPU of a full
robot run, and some robots drive a browser or a desktop session that cannot be
shared. Start low and raise it while watching the machine.

If a robot run can take longer than the job's lock, raise `lock_duration` to match,
otherwise the engine will hand the job to another worker while the robot is still
running.
