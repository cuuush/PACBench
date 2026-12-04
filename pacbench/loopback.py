"""Run a loopback server until its owner closes the context."""
import selectors
import socket
import threading
from contextlib import ExitStack, contextmanager


@contextmanager
def serving(server):
    with ExitStack() as resources:
        resources.callback(server.server_close)
        stop, wake = socket.socketpair()
        resources.enter_context(stop)
        resources.enter_context(wake)
        ready = resources.enter_context(selectors.DefaultSelector())
        ready.register(stop, selectors.EVENT_READ)
        ready.register(server, selectors.EVENT_READ)

        def accept():
            while True:
                for key, _ in ready.select():
                    if key.fileobj is stop:
                        return
                    server._handle_request_noblock()  # Same dispatch as serve_forever.

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            yield
        finally:
            wake.sendall(b'x')
            thread.join()
