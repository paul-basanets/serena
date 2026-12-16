# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import signal
import sys
import threading
from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any, BinaryIO

from serena.shared_mode.connection import SharedConnection
from serena.shared_mode.instance import SharedInstance, SharedServerStartError
from serena.util.python_process import python_command

RequestId = int | str


@dataclass(frozen=True)
class RelayArguments:
    """
    What a relay process needs to know.
    """

    socket_path: str
    server_command: list[str]
    """
    the command which starts a shared server on the socket
    """
    server_dir: str
    """
    the folder in which to run that command. It must not depend on the session, whose current folder may be deleted
    while the server is still needed.
    """
    fallback_command: list[str]
    """
    the command to run instead if the server cannot be started
    """

    def to_command(self) -> list[str]:
        """
        :return: the command which runs a relay with these arguments
        """
        return python_command("-m", "serena.shared_mode.relay", json.dumps(asdict(self)))


@dataclass(frozen=True)
class _Message:
    """
    A line sent by either side, of which only the properties of a JSON-RPC message that concern the relay are known.
    """

    line: bytes
    method: str | None = None
    id: RequestId | None = None
    cancelled_id: RequestId | None = None
    """
    the id of the request that is cancelled by this message, to which there will be no answer
    """

    @classmethod
    def parse(cls, line: bytes) -> "_Message":
        """
        :param line: the line, which need not be a valid message
        """
        try:
            content = json.loads(line.decode(errors="replace"))
        except (ValueError, RecursionError):
            return cls(line)
        if not isinstance(content, dict):
            return cls(line)
        method, message_id, params = content.get("method"), content.get("id"), content.get("params")
        cancelled_id = params.get("requestId") if method == "notifications/cancelled" and isinstance(params, dict) else None
        return cls(
            line,
            method=method if isinstance(method, str) else None,
            id=message_id if isinstance(message_id, RequestId) else None,
            cancelled_id=cancelled_id if isinstance(cancelled_id, RequestId) else None,
        )

    def get_request_id(self) -> RequestId | None:
        """
        :return: the id of the request, or None if this is not a request
        """
        return self.id if self.method is not None else None

    def get_answered_id(self) -> RequestId | None:
        """
        :return: the id of the request that is answered, or None if this is not an answer
        """
        return self.id if self.method is None else None


class _ClientOutput:
    """
    The messages to the client, which several threads can write.
    """

    _ERROR_CODE = -32000

    def __init__(self, stdout: BinaryIO) -> None:
        self._stdout = stdout
        self._lock = threading.Lock()

    def write(self, line: bytes) -> None:
        # if the client no longer reads, it is gone, and the relay ends because of its closed stdin
        with self._lock, suppress(OSError):
            self._stdout.write(line)
            self._stdout.flush()

    def answer(self, request_id: RequestId, result: dict[str, Any]) -> None:
        self._write_message(id=request_id, result=result)

    def answer_with_error(self, request_id: RequestId, message: str) -> None:
        self._write_message(id=request_id, error={"code": self._ERROR_CODE, "message": message})

    def _write_message(self, **content: Any) -> None:
        self.write(json.dumps({"jsonrpc": "2.0", **content}).encode() + b"\n")


class _ServerLink:
    """
    The exchange of messages with the server over a single connection.
    When the connection ends, all requests that have not been answered are answered with an error.
    """

    def __init__(self, connection: SharedConnection, output: _ClientOutput) -> None:
        self._connection = connection
        self._output = output
        self._lock = threading.Lock()
        self._pending: set[RequestId] = set()
        self._ended = False
        threading.Thread(target=self._pass_on_server_messages, name="ServerMessages", daemon=True).start()

    def forward(self, message: _Message) -> bool:
        """
        Passes a message on to the server.

        :param message: the client's message
        :return: False if the connection had already ended, in which case the message was not taken over
        """
        request_id = message.get_request_id()
        with self._lock:
            if self._ended:
                return False
            if request_id is not None:
                self._pending.add(request_id)
            if message.cancelled_id is not None:
                self._pending.discard(message.cancelled_id)

        # send outside the lock, which is needed for processing the answers that are coming in at the same time.
        # A failure is also noticed by the thread that reads from the connection, which then answers the request.
        with suppress(OSError):
            self._connection.send(message.line)
        return True

    def _pass_on_server_messages(self) -> None:
        try:
            while line := self._connection.receive():
                answered_id = _Message.parse(line).get_answered_id()
                if answered_id is not None:
                    with self._lock:
                        self._pending.discard(answered_id)
                self._output.write(line)
        finally:
            self._connection.close()
            self._on_end()

    def _on_end(self) -> None:
        with self._lock:
            self._ended = True
            lost_ids, self._pending = self._pending, set()
        for request_id in lost_ids:
            self._output.answer_with_error(request_id, "Serena stopped during this call. The call may have been partly applied.")
        print("Serena's shared server has stopped.", file=sys.stderr, flush=True)


class StdioRelay:
    """
    Passes the messages of a client, which uses the stdio transport, on to a shared server and vice versa.
    If the server is lost, it is started again when the client needs it for a request.
    """

    def __init__(self, instance: SharedInstance, stdin: BinaryIO, stdout: BinaryIO) -> None:
        """
        :param instance: the shared server
        :param stdin: the stream with the client's messages
        :param stdout: the stream for the messages to the client
        """
        self._instance = instance
        self._stdin = stdin
        self._output = _ClientOutput(stdout)
        self._handshake: list[_Message] = []
        """
        the messages with which the client has initialized its session; empty for clients using a protocol without this
        """

    def run(self) -> int:
        """
        Relays messages until the client closes its stream or the server cannot be started again.

        :return: the exit code for the process: 0 if the client has closed its stream, 1 if the server is unavailable
        :raises SharedServerStartError: if the server is unavailable from the start, in which case nothing was read from stdin
        """
        link = _ServerLink(self._instance.connect(), self._output)
        for line in self._stdin:
            message = _Message.parse(line)
            self._remember_handshake(message)
            if link.forward(message):
                continue

            # the server is gone: start it again only if this is needed to answer a request of the user's session
            request_id = message.get_request_id()
            if request_id is None:
                continue
            if message.method == "ping":
                self._output.answer(request_id, {})
            elif message.method == "subscriptions/listen":
                self._output.answer_with_error(request_id, "Serena is not running. The next tool call will start it.")
            else:
                try:
                    link = self._resume_session(message)
                except SharedServerStartError as e:
                    self._output.answer_with_error(request_id, f"Serena has stopped and could not be restarted: {e}. See Serena's logs.")
                    return 1
        return 0

    def _remember_handshake(self, message: _Message) -> None:
        if message.method == "initialize":
            self._handshake = [message]
        elif message.method == "notifications/initialized":
            self._handshake[1:] = [message]

    def _resume_session(self, request: _Message) -> _ServerLink:
        """
        Continues the client's session on a new connection, starting the server if necessary.

        :param request: the request to pass on first
        :return: the link to the server, which has taken over the request
        :raises SharedServerStartError: if this is not possible
        """
        connection = self._instance.connect()
        if request.method == "initialize" or self._replay_handshake(connection):
            link = _ServerLink(connection, self._output)
            if link.forward(request):
                return link
        raise SharedServerStartError("the server stopped again at once")

    def _replay_handshake(self, connection: SharedConnection) -> bool:
        """
        Initializes the client's session on a new connection in the way the client has done it before.

        :return: False if the connection has ended
        """
        for message in self._handshake:
            try:
                connection.send(message.line)
            except OSError:
                return False

            # drop the answer, which the client has received already
            request_id = message.get_request_id()
            while request_id is not None:
                line = connection.receive()
                if not line:
                    return False
                if _Message.parse(line).get_answered_id() == request_id:
                    break
        return True


def main() -> None:
    # when interrupted, end like any other program instead of reporting a Python error
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    arguments = RelayArguments(**json.loads(sys.argv[1]))
    instance = SharedInstance(arguments.socket_path, arguments.server_command, arguments.server_dir)
    try:
        exit_code = StdioRelay(instance, sys.stdin.buffer, sys.stdout.buffer).run()
    except SharedServerStartError as e:
        print(f"Serena runs unshared: {e}. See Serena's logs.", file=sys.stderr, flush=True)
        os.execv(arguments.fallback_command[0], arguments.fallback_command)

    # exit without waiting for the thread that may be writing to the client, which Python's regular shutdown cannot handle
    os._exit(exit_code)


if __name__ == "__main__":
    main()
