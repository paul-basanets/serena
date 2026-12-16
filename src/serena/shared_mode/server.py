# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import signal
import sys
from contextlib import suppress

import anyio
from anyio.abc import SocketListener, SocketStream, TaskGroup
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.server.mcpserver import MCPServer
from mcp.shared.message import SessionMessage
from mcp.types import INTERNAL_ERROR, ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCResponse, jsonrpc_message_adapter

from serena.shared_mode.connection import SharedConnection
from serena.shared_mode.instance import SharedInstance

log = logging.getLogger(__name__)


class _FreezeGuard:
    """
    Ends this process if its event loop has not been running for a while. The typical cause is a regular expression with
    excessive backtracking: while it is being matched, no other Python code can run, including timeouts and signal handlers.
    """

    def __init__(self, timeout: float) -> None:
        """
        :param timeout: the time in seconds after which a process whose event loop does not run is ended
        """
        self._timeout = timeout

    async def run(self) -> None:
        """
        Guards the event loop until cancelled.
        """
        # let the operating system end the process by means of an alarm, which is postponed for as long as the loop is running
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        try:
            while True:
                signal.setitimer(signal.ITIMER_REAL, self._timeout)
                await anyio.sleep(self._timeout / 4)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


class SharedServer:
    """
    Serves an MCP server to any number of clients on a Unix socket, and stops once it has had no clients for a while.
    Every connection is an MCP session of its own, which uses the message format of the stdio transport.
    """

    IDLE_TIMEOUT_SECONDS = 600.0
    FREEZE_TIMEOUT_SECONDS = 60.0
    _GREETING_TIMEOUT_SECONDS = 5.0
    _ACCEPT_RETRY_INTERVAL_SECONDS = 1.0

    def __init__(
        self,
        mcp_server: MCPServer,
        socket_path: str,
        idle_timeout: float = IDLE_TIMEOUT_SECONDS,
        freeze_timeout: float = FREEZE_TIMEOUT_SECONDS,
    ) -> None:
        """
        :param mcp_server: the server to make available
        :param socket_path: the path of the socket to listen on
        :param idle_timeout: the time in seconds without any client after which the server stops
        :param freeze_timeout: the time in seconds after which the process is ended if it is frozen
        """
        self._mcp_server = mcp_server
        self._socket_path = socket_path
        self._idle_timeout = idle_timeout
        self._freeze_guard = _FreezeGuard(freeze_timeout)
        self._num_connections = 0
        self._idle_since = 0.0

    def run(self) -> None:
        """
        Serves clients until there have been none for the idle timeout.
        Returns immediately if another server is listening on the socket already.
        """
        if self._is_path_in_use():
            log.info("Another server is listening on %s already", self._socket_path)
            return
        anyio.run(self._serve)

    def _is_path_in_use(self) -> bool:
        try:
            SharedConnection.open(self._socket_path, self._GREETING_TIMEOUT_SECONDS).close()
        except TimeoutError:
            return True  # a server that is merely slow must not lose its socket
        except OSError:
            return False
        return True

    async def _serve(self) -> None:
        self._idle_since = anyio.current_time()
        listener = await anyio.create_unix_listener(self._socket_path)
        log.info("Listening on %s", self._socket_path)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(self._accept_connections, listener, task_group)
            task_group.start_soon(self._freeze_guard.run)

            # wait until the server is idle (this sleeps until the earliest possible end, it does not poll)
            while (remaining_time := self._get_min_remaining_time()) > 0:  # noqa: ASYNC110
                await anyio.sleep(remaining_time)

            # stop accepting connections; there is no suspension point between this and the check above, such that no
            # client can be greeted anymore
            self._remove_socket_file()
            await listener.aclose()
            log.info("Stopping, as there have been no clients for %s seconds", self._idle_timeout)
            task_group.cancel_scope.cancel()

    def _remove_socket_file(self) -> None:
        # if the lock is taken, a client is about to start another server, to which the file will belong
        with suppress(OSError), SharedInstance.create_lock(self._socket_path, timeout=0):
            os.unlink(self._socket_path)

    async def _accept_connections(self, listener: SocketListener, task_group: TaskGroup) -> None:
        # a client that arrives at the very moment of the shutdown makes the listener notice that it has been closed
        with suppress(anyio.ClosedResourceError):
            while True:
                try:
                    await listener.serve(self._handle_connection, task_group)
                except anyio.BrokenResourceError as e:
                    # this need not be permanent, e.g. if too many files are open
                    log.warning("Cannot accept clients at the moment: %s", e.__cause__)
                    await anyio.sleep(self._ACCEPT_RETRY_INTERVAL_SECONDS)

    def _get_min_remaining_time(self) -> float:
        """
        :return: the time in seconds for which the server will continue to run at least; not positive if it is to stop now
        """
        if self._num_connections > 0:
            return self._idle_timeout
        return self._idle_since + self._idle_timeout - anyio.current_time()

    async def _handle_connection(self, stream: SocketStream) -> None:
        self._num_connections += 1
        log.info("Client connected (number of clients: %d)", self._num_connections)
        try:
            async with stream:
                await stream.send(SharedConnection.GREETING)
                await self._run_session(stream)
        except anyio.BrokenResourceError:
            log.info("Client left before it was greeted")
        except Exception:
            log.exception("Connection failed")
        finally:
            self._num_connections -= 1
            self._idle_since = anyio.current_time()
            log.info("Client disconnected (number of clients: %d)", self._num_connections)

    async def _run_session(self, stream: SocketStream) -> None:
        """
        Runs an MCP session until the client disconnects and its running calls have ended.
        """
        incoming_sender, incoming_receiver = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        outgoing_sender, outgoing_receiver = anyio.create_memory_object_stream[SessionMessage](0)
        # noinspection PyProtectedMember
        lowlevel_server = self._mcp_server._lowlevel_server
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(self._receive_messages, stream, incoming_sender)
            task_group.start_soon(self._send_messages, outgoing_receiver, stream)
            await lowlevel_server.run(incoming_receiver, outgoing_sender, lowlevel_server.create_initialization_options())
            task_group.cancel_scope.cancel()

    @staticmethod
    async def _receive_messages(stream: SocketStream, messages: MemoryObjectSendStream[SessionMessage | Exception]) -> None:
        lines = BufferedByteReceiveStream(stream)
        async with messages:
            with suppress(anyio.IncompleteRead, anyio.BrokenResourceError, anyio.ClosedResourceError):
                while True:
                    line = await lines.receive_until(b"\n", max_bytes=sys.maxsize)
                    message: SessionMessage | Exception
                    try:
                        content = line.decode(errors="replace")
                        message = SessionMessage(jsonrpc_message_adapter.validate_json(content, by_name=False))
                    except ValueError as e:
                        message = e
                    await messages.send(message)

    @classmethod
    async def _send_messages(cls, messages: MemoryObjectReceiveStream[SessionMessage], stream: SocketStream) -> None:
        async with messages:
            async for message in messages:
                line = cls._encode(message.message)
                # if the client is gone, keep consuming the messages of the calls that are still running
                with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
                    await stream.send(line)

    @staticmethod
    def _encode(message: JSONRPCMessage) -> bytes:
        """
        :return: the line representing the message, or an error if it is an answer that cannot be represented,
            e.g. because it contains the name of a file which is not valid Unicode
        """
        try:
            content = message.model_dump_json(by_alias=True, exclude_unset=True)
        except ValueError as e:
            if not isinstance(message, JSONRPCResponse):
                raise
            log.warning("The answer to request %s could not be encoded: %s", message.id, e)
            error = ErrorData(code=INTERNAL_ERROR, message=f"The answer could not be encoded: {e}")
            content = JSONRPCError(jsonrpc="2.0", id=message.id, error=error).model_dump_json(by_alias=True, exclude_unset=True)
        return content.encode() + b"\n"
