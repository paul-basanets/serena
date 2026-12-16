# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import sys
from contextlib import suppress

import anyio
from anyio.abc import SocketListener, SocketStream, TaskGroup
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.server.mcpserver import MCPServer
from mcp.shared.message import SessionMessage
from mcp.types import jsonrpc_message_adapter

from serena.shared_mode.connection import SharedConnection

log = logging.getLogger(__name__)


class SharedServer:
    """
    Serves an MCP server to any number of clients on a Unix socket, and stops once it has had no clients for a while.
    Every connection is an MCP session of its own, which uses the message format of the stdio transport.
    """

    IDLE_TIMEOUT_SECONDS = 600.0
    _GREETING_TIMEOUT_SECONDS = 5.0

    def __init__(self, mcp_server: MCPServer, socket_path: str, idle_timeout: float = IDLE_TIMEOUT_SECONDS) -> None:
        """
        :param mcp_server: the server to make available
        :param socket_path: the path of the socket to listen on
        :param idle_timeout: the time in seconds without any client after which the server stops
        """
        self._mcp_server = mcp_server
        self._socket_path = socket_path
        self._idle_timeout = idle_timeout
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

            # wait until the server is idle (this sleeps until the earliest possible end, it does not poll)
            while (remaining_time := self._get_min_remaining_time()) > 0:  # noqa: ASYNC110
                await anyio.sleep(remaining_time)

            # stop accepting connections; there is no suspension point between this and the check above, such that no
            # client can be greeted anymore. The socket's file may belong to another server by now and is therefore kept.
            await listener.aclose()
            log.info("Stopping, as there have been no clients for %s seconds", self._idle_timeout)
            task_group.cancel_scope.cancel()

    async def _accept_connections(self, listener: SocketListener, task_group: TaskGroup) -> None:
        # a client that arrives at the very moment of the shutdown makes the listener notice that it has been closed
        with suppress(anyio.ClosedResourceError):
            await listener.serve(self._handle_connection, task_group)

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

    @staticmethod
    async def _send_messages(messages: MemoryObjectReceiveStream[SessionMessage], stream: SocketStream) -> None:
        async with messages:
            async for message in messages:
                line = message.message.model_dump_json(by_alias=True, exclude_unset=True).encode() + b"\n"
                # if the client is gone, keep consuming the messages of the calls that are still running
                with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
                    await stream.send(line)
