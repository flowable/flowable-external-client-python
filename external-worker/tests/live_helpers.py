"""Helpers for tests that run against a real Flowable engine."""
import os

import requests
from requests.auth import HTTPBasicAuth

BASE_URL = os.getenv('FLOWABLE_URL', 'http://localhost:8090')
AUTH = HTTPBasicAuth(os.getenv('FLOWABLE_USER', 'admin'), os.getenv('FLOWABLE_PASSWORD', 'test'))


def live_enabled() -> bool:
    return os.getenv('FLOWABLE_LIVE') is not None


def latest_definition_id(key: str) -> str:
    r = requests.get(BASE_URL + '/process-api/repository/process-definitions',
                     params={'key': key, 'latest': 'true'}, auth=AUTH, timeout=30)
    r.raise_for_status()
    data = r.json().get('data') or []
    if not data:
        raise AssertionError('no deployed process definition with key ' + key)
    return data[0]['id']


def start_process(definition_id: str) -> str:
    r = requests.post(BASE_URL + '/process-api/runtime/process-instances',
                      json={'processDefinitionId': definition_id}, auth=AUTH, timeout=30)
    r.raise_for_status()
    return r.json()['id']


def delete_process(process_instance_id: str) -> None:
    requests.delete(BASE_URL + '/process-api/runtime/process-instances/' + process_instance_id,
                    auth=AUTH, timeout=30)


def is_finished(process_instance_id: str) -> bool:
    r = requests.get(BASE_URL + '/process-api/history/historic-process-instances/' + process_instance_id,
                     auth=AUTH, timeout=30)
    if r.status_code != 200:
        return False
    return r.json().get('endTime') is not None


def executed_activity_ids(process_instance_id: str):
    r = requests.get(BASE_URL + '/process-api/history/historic-activity-instances',
                     params={'processInstanceId': process_instance_id, 'size': 100}, auth=AUTH, timeout=30)
    r.raise_for_status()
    return sorted({a['activityId'] for a in r.json().get('data', [])})


def variable(process_instance_id: str, name: str):
    r = requests.get(BASE_URL + '/process-api/history/historic-variable-instances',
                     params={'processInstanceId': process_instance_id, 'variableName': name},
                     auth=AUTH, timeout=30)
    r.raise_for_status()
    data = r.json().get('data') or []
    return data[0]['variable'] if data else None
