import threading


class ExternalWorkerSubscription(object):
    """A running subscription. Created by ExternalWorkerClient.subscribe."""

    def __init__(self, thread: threading.Thread, event: threading.Event):
        self.thread = thread
        self.event = event

    def unsubscribe(self, timeout: float = None):
        self.event.set()
        self.thread.join(timeout)
