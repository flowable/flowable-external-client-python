class FlowableRestException(Exception):
    """Raised when Flowable answers a request with an unexpected status.

    ``status_code`` and ``content`` are kept as attributes so an on_error
    handler can tell one failure from another, for example to stop a
    subscription on 401 but keep going on 409.
    """

    def __init__(self, status_code, content=None):
        self.status_code = status_code
        self.content = content
        if content is not None and content != '':
            super().__init__("Failed to call Flowable with status code " + str(status_code) + " and content '" + content + "'")
        else:
            super().__init__("Failed to call Flowable with status code " + str(status_code))
