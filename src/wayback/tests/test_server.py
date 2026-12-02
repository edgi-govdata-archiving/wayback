import socket
import struct
import threading
from typing import Callable, Optional


class BadWebServer:
    """
    A server that can misbehave during tests in useful ways to cause various
    network- and HTTP-level errors.

    Based on https://alexwlchan.net/notes/2024/simulate-a-readerror-54-connection-reset/
    """

    def __init__(self) -> None:
        self.socket = socket.socket()
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.handler_thread: Optional[threading.Thread] = None
        self.address: tuple = ('127.0.0.1', 9000)

    def start(self) -> tuple:
        self.socket.bind(('127.0.0.1', 0))
        self.address = self.socket.getsockname()
        self.handler_thread = threading.Thread(target=self.handle_traffic, daemon=True)
        self.handler_thread.start()
        return self.address

    def stop(self, timeout: float = 2) -> None:
        self.socket.close()
        if self.handler_thread:
            self.handler_thread.join(timeout)

    @property
    def http_url(self) -> str:
        return f'http://{self.address[0]}:{self.address[1]}/'

    # TODO: use Self for return value when we get to Python 3.11.
    def __enter__(self) -> 'BadWebServer':
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    def handle_traffic(self) -> None: ...


class ConnectionRefusedServer(BadWebServer):
    """
    This server stops immediately, leading the system to refuse connections to
    the port it would have used.
    """

    def start(self) -> tuple:
        address = super().start()
        self.stop()
        return address


class ConnectionResetServer(BadWebServer):
    """
    This server resets a connection immediately after receiving it.
    """

    def handle_traffic(self) -> None:
        self.socket.listen(1)
        while True:
            try:
                connection, _ = self.socket.accept()
            except ConnectionAbortedError:
                break

            # When we get a connection, we set some socket options that
            # will cause us to reset the connection.
            #
            # Quoting crowbent (https://stackoverflow.com/a/6440364/1558022):
            #
            #     Turn the SO_LINGER socket option on and set the linger time
            #     to 0 seconds. This will cause TCP to abort the connection
            #     when it is closed, flush the data and send a RST.
            #     See section 7.5 and example 15.21 in UNP.
            #
            linger_on_off = 1
            linger_time = 0

            connection.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_LINGER,
                struct.pack('ii', linger_on_off, linger_time),
            )
            connection.close()


class EarlyDisconnectServer(BadWebServer):
    """
    This server gracefully hangs up a connection immediately after accepting.
    """

    def handle_traffic(self) -> None:
        self.socket.listen(1)
        while True:
            try:
                connection, _ = self.socket.accept()
            except (ConnectionAbortedError, OSError):
                break

            try:
                connection.shutdown(socket.SHUT_WR)
            except OSError:
                ...

            # Drain the connection of data already on the wire to ensure we
            # don't wind up sending a reset to the client.
            data = b'x'
            while data:
                try:
                    data = connection.recv(1024, socket.MSG_DONTWAIT)
                except OSError:
                    break

            connection.close()


class SimpleTcpServer(BadWebServer):
    """
    Extra-simple TCP server for tests. Provide a handler function that writes
    to a socket connection representing the request via
    ``SimpleTcpServer(handler=my_callable)`` or
    ``server_instance.handler = my_callable``.
    """

    def __init__(self, *, handler: Callable[[socket.socket], None]) -> None:
        self.handler = handler
        super().__init__()

    def handle_traffic(self) -> None:
        if not callable(self.handler):
            raise RuntimeError('You must set `server.handler` before starting the server')

        self.socket.listen(1)
        while True:
            try:
                connection, _ = self.socket.accept()
            except (ConnectionAbortedError, OSError):
                break

            self.handler(connection)

            try:
                connection.shutdown(socket.SHUT_WR)
            except OSError:
                ...

            # Drain the connection of data already on the wire to ensure we
            # don't wind up sending a reset to the client.
            data = b'x'
            while data:
                try:
                    data = connection.recv(1024, socket.MSG_DONTWAIT)
                except OSError:
                    break

            connection.close()
