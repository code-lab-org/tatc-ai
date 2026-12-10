import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

from eval.cases import Clock, build_cases


def fixed_clock():
    return Clock(datetime(2026, 1, 1, tzinfo=timezone.utc))


def case_by_id(case_id, clock=None):
    if clock is None:
        clock = fixed_clock()
    return next(case for case in build_cases(clock) if case.id == case_id)


class LocalHTTPServer:
    """Loopback ThreadingHTTPServer with fast shutdown polling for offline HTTP tests."""

    def __init__(self, handler_cls, **server_attrs):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.httpd.daemon_threads = True
        for key, value in server_attrs.items():
            setattr(self.httpd, key, value)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
