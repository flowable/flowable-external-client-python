"""A fake Flowable engine for testing the subscriber without a real one.

Cassettes cannot express what matters here: they have no notion of "and then no
more jobs", and once several consumers are involved the number and interleaving
of acquire calls varies between runs, so a fixed recording diverges on replay.
A small HTTP server has neither problem and runs in milliseconds.
"""
import json
import threading
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    """Threaded, and without the reverse DNS lookup.

    Consumers hit the engine concurrently, so a single-threaded server would
    serialise them. HTTPServer.server_bind also calls socket.getfqdn(), which
    can block for tens of seconds on machines where the reverse lookup is slow;
    the resulting server_name is only used to fill in CGI variables we do not
    need.
    """

    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class FakeEngine(object):
    """Serves queued batches of jobs and records what was sent back."""

    def __init__(self, acquire_status: int = 200, result_status: int = 204,
                 drop_result_response: bool = False, status_by_operation: dict = None):
        self.acquire_status = acquire_status
        self.result_status = result_status
        # Per-operation overrides, e.g. {'complete': 400, 'fail': 204}, so a test
        # can refuse a completion while still accepting the failure that follows.
        self.status_by_operation = status_by_operation or {}
        # Accept the result but close the connection without answering, so the
        # client cannot tell whether the engine applied it.
        self.drop_result_response = drop_result_response

        self._lock = threading.Lock()
        self._queued = []
        self.acquire_requests = []
        self.result_requests = []

        engine = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')

                if self.path.endswith('/acquire/jobs'):
                    status, payload = engine._on_acquire(body)
                else:
                    status, payload = engine._on_result(self.path, body)
                    if status is None:
                        self.close_connection = True
                        return

                encoded = json.dumps(payload).encode() if payload is not None else b''
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                if encoded:
                    self.wfile.write(encoded)

            def log_message(self, *args):
                pass  # keep test output quiet

        self._server = _Server(('127.0.0.1', 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _on_acquire(self, body):
        with self._lock:
            self.acquire_requests.append(body)
            if self.acquire_status != 200:
                return self.acquire_status, {'message': 'nope'}
            # Hand out one queued batch, then nothing, so consumers go idle.
            batch = self._queued.pop(0) if self._queued else []
        return 200, batch

    def _on_result(self, path, body):
        operation = path.rsplit('/', 1)[-1]
        with self._lock:
            status = self.status_by_operation.get(operation, self.result_status)
            self.result_requests.append({'path': path, 'body': body, 'status': status})
            if self.drop_result_response:
                return None, None
        return status, None if status == 204 else {'message': 'refused'}

    @staticmethod
    def _job(job_id: str):
        """A job shaped like the one a real engine returns."""
        return {
            'id': job_id,
            'processInstanceId': 'PRC-' + job_id,
            'elementId': 'externalWorkerTask',
            'elementName': 'External Worker task',
            'retries': 3,
            'scopeType': 'bpmn',
            'variables': [{'name': 'initiator', 'type': 'string', 'value': 'admin', 'valueUrl': None}],
        }

    def queue_jobs(self, *job_ids, batch: bool = False):
        """Queue jobs, one per acquire by default, or all in one batch."""
        with self._lock:
            if batch:
                self._queued.append([self._job(job_id) for job_id in job_ids])
            else:
                self._queued.extend([[self._job(job_id)] for job_id in job_ids])

    def accepted(self, operation: str):
        """Requests for one operation that the engine answered successfully."""
        with self._lock:
            return [r for r in self.result_requests
                    if r['path'].endswith('/' + operation) and r['status'] == 204]

    def completed_job_ids(self):
        with self._lock:
            return [r['path'].split('/')[-2] for r in self.result_requests if r['path'].endswith('/complete')]

    def worker_ids_used(self):
        with self._lock:
            return {r['body'].get('workerId') for r in self.result_requests}

    @property
    def url(self):
        host, port = self._server.server_address
        return 'http://%s:%d' % (host, port)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
