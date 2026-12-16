# SPDX-License-Identifier: GPL-3.0-or-later

import socket
from contextlib import suppress


class SharedConnection:
    """
    A client's connection to a shared server, over which both sides send messages of one line each.
    """

    GREETING = b"serena-shared-ready\n"
    """
    the line with which a server that is able to serve begins every connection
    """

    def __init__(self, connected_socket: socket.socket) -> None:
        """
        :param connected_socket: the socket, whose greeting has not been read yet
        """
        self._socket = connected_socket
        self._reader = connected_socket.makefile("rb")

    @classmethod
    def open(cls, socket_path: str, timeout: float) -> "SharedConnection":
        """
        Connects to the server that listens on the given path.

        :param socket_path: the path of the server's socket
        :param timeout: the time in seconds within which the server must accept and greet
        :return: the connection, which is ready for use
        :raises TimeoutError: if there is a server but it does not greet in time
        :raises OSError: if there is no server, or it closes the connection without a greeting
        """
        new_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            new_socket.settimeout(timeout)
            new_socket.connect(socket_path)
            connection = cls(new_socket)
            if connection._reader.readline() != cls.GREETING:
                raise ConnectionError(f"The server on {socket_path} does not accept connections")
            new_socket.settimeout(None)
        except BaseException:
            new_socket.close()
            raise
        return connection

    def send(self, line: bytes) -> None:
        """
        :param line: the complete line to send, including the line break
        :raises OSError: if the connection was lost
        """
        self._socket.sendall(line)

    def receive(self) -> bytes:
        """
        Waits for the next line.

        :return: the complete line, including the line break, or an empty value if the connection has ended.
            A line that was cut off by the end of the connection is discarded.
        """
        try:
            line = self._reader.readline()
        except ConnectionError:
            return b""
        return line if line.endswith(b"\n") else b""

    def close(self) -> None:
        """
        Ends the connection, including a call of :meth:`receive` that is waiting in another thread.
        """
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
