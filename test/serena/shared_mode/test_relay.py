import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal

import pytest
from mcp import MCPError
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent

from serena.shared_mode.relay import RelayArguments

from .conftest import (
    TOY_SERVER,
    await_loss_of_server,
    await_toy_calls,
    kill_server,
    relay_pids,
    server_pids,
    toy_server_command,
    wait_until,
)

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets"),
    pytest.mark.timeout(60),
]

LARGE_TEXT = "x" * 5_000_000


def relay_command(
    socket_path: str,
    server_command: Sequence[str] | None = None,
    fallback_command: Sequence[str] = (sys.executable, "-c", "raise SystemExit('unexpected fallback')"),
    **timeouts: float,
) -> list[str]:
    if server_command is None:
        server_command = toy_server_command(socket_path, **timeouts)
    return RelayArguments(socket_path, list(server_command), str(Path(socket_path).parent), list(fallback_command)).to_command()


@asynccontextmanager
async def sdk_client(
    command: Sequence[str], log_path: Path, mode: Literal["auto", "legacy", "2026-07-28"] = "auto"
) -> AsyncIterator[Client]:
    with open(log_path, "w") as log_file:
        parameters = StdioServerParameters(command=command[0], args=list(command[1:]))
        async with Client(stdio_client(parameters, errlog=log_file), mode=mode) as client:
            yield client


async def echo(client: Client, text: str) -> str:
    result = await client.call_tool("echo", {"text": text})
    [content] = result.content
    assert isinstance(content, TextContent)
    return content.text


class RawRelay:
    """
    A relay whose input and output are accessed line by line.
    """

    def __init__(self, command: Sequence[str], log_path: Path) -> None:
        self.log_path = log_path
        with open(log_path, "w") as log_file:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log_file)

    def send_line(self, line: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(line)
        self.process.stdin.flush()

    def send(self, **message: Any) -> None:
        self.send_line(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def receive_line(self) -> bytes:
        assert self.process.stdout is not None
        return self.process.stdout.readline()

    def receive(self) -> dict[str, Any]:
        return json.loads(self.receive_line())

    def initialize(self) -> None:
        self.send(
            id="handshake",
            method="initialize",
            params={"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "raw", "version": "1"}},
        )
        assert self.receive()["id"] == "handshake"
        self.send(method="notifications/initialized")

    def start_call(self, request_id: int, tool: str, **arguments: Any) -> None:
        self.send(id=request_id, method="tools/call", params={"name": tool, "arguments": arguments})


RelayStarter = Callable[[Sequence[str]], RawRelay]


@pytest.fixture
def start_relay(socket_dir: Path) -> Iterator[RelayStarter]:
    relays: list[RawRelay] = []

    def start(command: Sequence[str]) -> RawRelay:
        relay = RawRelay(command, socket_dir / f"relay{len(relays)}.log")
        relays.append(relay)
        return relay

    yield start

    for relay in relays:
        relay.process.kill()
        relay.process.wait()
        for stream in (relay.process.stdin, relay.process.stdout):
            assert stream is not None
            with suppress(OSError):
                stream.close()


@pytest.mark.parametrize("mode", ["auto", "legacy", "2026-07-28"])
def test_calls_work_before_and_after_a_restart(socket_path: str, tmp_path: Path, mode: Literal["auto", "legacy", "2026-07-28"]) -> None:
    async def run() -> None:
        log_path = tmp_path / "relay.log"
        async with sdk_client(relay_command(socket_path), log_path, mode) as client:
            assert await echo(client, "before") == "before"
            await asyncio.to_thread(kill_server, socket_path, [log_path])
            assert await echo(client, "after") == "after"

    asyncio.run(run())


def test_pending_call_fails_when_the_server_dies(socket_path: str, tmp_path: Path) -> None:
    async def run() -> None:
        async with sdk_client(relay_command(socket_path), tmp_path / "relay.log") as client:
            call = asyncio.create_task(client.call_tool("slow", {"seconds": 30}))
            await asyncio.to_thread(await_toy_calls, socket_path, 1)
            await asyncio.to_thread(kill_server, socket_path)
            with pytest.raises(MCPError, match="partly applied"):
                await asyncio.wait_for(call, timeout=5)

    asyncio.run(run())


def test_frozen_server_is_replaced(socket_path: str, tmp_path: Path) -> None:
    async def run() -> None:
        command = relay_command(socket_path, freeze_timeout=3)
        log_path = tmp_path / "b.log"
        async with sdk_client(command, tmp_path / "a.log") as a, sdk_client(command, log_path) as b:
            with pytest.raises(MCPError, match="partly applied"):
                await asyncio.wait_for(a.call_tool("freeze"), timeout=15)
            await asyncio.to_thread(await_loss_of_server, [log_path])
            assert await echo(b, "after") == "after"

    asyncio.run(run())


def test_cancelled_call_is_not_answered_when_the_server_dies(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()
    relay.start_call(1, "slow", seconds=30)
    await_toy_calls(socket_path, 1)

    relay.send(method="notifications/cancelled", params={"requestId": 1})
    relay.start_call(2, "echo", text="x")  # its answer shows that the server has received the cancellation
    assert relay.receive()["id"] == 2
    kill_server(socket_path, [relay.log_path])

    relay.send(id=3, method="ping")
    assert relay.receive()["id"] == 3


def test_answer_cut_off_by_a_dying_server_becomes_an_error(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()

    # the first answer, which is not being read, occupies the relay, such that the server can send only a part of the second
    relay.start_call(1, "echo", text=LARGE_TEXT)
    relay.start_call(2, "echo", text=LARGE_TEXT)
    await_toy_calls(socket_path, 2)
    assert relay.process.stdout is not None
    start_of_first_answer = relay.process.stdout.read(1)  # the relay passes on complete lines only, so it has the entire answer
    kill_server(socket_path)

    assert json.loads(start_of_first_answer + relay.receive_line())["result"]["content"][0]["text"] == LARGE_TEXT
    answer = relay.receive()
    assert answer["id"] == 2
    assert "partly applied" in answer["error"]["message"]


def test_simultaneous_restarts_give_one_server(socket_path: str, tmp_path: Path) -> None:
    async def run() -> None:
        command = relay_command(socket_path)
        logs = [tmp_path / f"relay{i}.log" for i in range(3)]
        async with sdk_client(command, logs[0]) as a, sdk_client(command, logs[1]) as b, sdk_client(command, logs[2]) as c:
            await asyncio.to_thread(kill_server, socket_path, logs)
            assert await asyncio.gather(echo(a, "a"), echo(b, "b"), echo(c, "c")) == ["a", "b", "c"]
            assert len(server_pids(socket_path)) == 1

    asyncio.run(run())


def test_background_messages_do_not_restart_the_server(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()
    kill_server(socket_path, [relay.log_path])

    relay.send(id=1, method="ping")
    relay.send(id=2, method="subscriptions/listen", params={"notifications": {"toolsListChanged": True}})
    relay.send(method="notifications/cancelled", params={"requestId": 1})

    assert relay.receive() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    answer = relay.receive()
    assert (answer["id"], answer["error"]["code"]) == (2, -32000)
    time.sleep(1)
    assert server_pids(socket_path) == []


def test_failed_restart_answers_the_call_and_exits(socket_path: str, start_relay: RelayStarter) -> None:
    run_once = """
import os, pathlib, sys
marker = pathlib.Path(sys.argv[2] + ".started")
if marker.exists():
    sys.exit(1)
marker.touch()
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
"""
    relay = start_relay(relay_command(socket_path, server_command=[sys.executable, "-c", run_once, TOY_SERVER, socket_path]))
    relay.initialize()
    kill_server(socket_path, [relay.log_path])

    relay.start_call(1, "echo", text="x")

    answer = relay.receive()
    assert answer["id"] == 1
    assert "could not be restarted" in answer["error"]["message"]
    assert relay.process.wait(timeout=5) == 1


def test_failed_first_start_runs_the_fallback_command(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(
        relay_command(
            socket_path,
            server_command=[sys.executable, "-c", "raise SystemExit(1)"],
            fallback_command=[sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.readline())"],
        )
    )

    relay.send_line(b"the first line\n")

    assert relay.receive_line() == b"the first line\n"


def test_closing_stdin_ends_the_relay_during_a_call(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()
    relay.start_call(1, "slow", seconds=30)

    assert relay.process.stdin is not None
    relay.process.stdin.close()

    assert relay.process.wait(timeout=5) == 0


def test_large_messages_in_both_directions(socket_path: str, tmp_path: Path) -> None:
    async def run() -> None:
        texts = [str(i) + LARGE_TEXT for i in range(4)]
        async with sdk_client(relay_command(socket_path), tmp_path / "relay.log") as client:
            answers = await asyncio.wait_for(asyncio.gather(*(echo(client, text) for text in texts)), timeout=30)
        assert answers == texts

    asyncio.run(run())


def test_server_stops_after_a_listening_session_was_killed(socket_path: str, tmp_path: Path) -> None:
    async def run() -> None:
        async with sdk_client(relay_command(socket_path, idle_timeout=1), tmp_path / "relay.log", "2026-07-28") as client:
            async with client.listen(tools_list_changed=True):
                await asyncio.sleep(2)
                assert len(server_pids(socket_path)) == 1

                [relay_pid] = relay_pids(socket_path)
                os.kill(relay_pid, signal.SIGKILL)

                await asyncio.to_thread(wait_until, lambda: server_pids(socket_path) == [], 5)

    asyncio.run(run())


def test_request_with_invalid_encoding_is_answered(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()
    request = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "\xff"}}}\n'

    relay.send_line(request)
    assert relay.receive()["result"]["content"][0]["text"] == "\ufffd"

    kill_server(socket_path, [relay.log_path])
    relay.send_line(request)
    assert relay.receive()["result"]["content"][0]["text"] == "\ufffd"


def test_malformed_line_is_survived(socket_path: str, start_relay: RelayStarter) -> None:
    relay = start_relay(relay_command(socket_path))
    relay.initialize()

    relay.send_line(b"not json\n")
    relay.start_call(1, "echo", text="x")

    answer = relay.receive()
    while answer.get("id") != 1:
        answer = relay.receive()
    assert answer["result"]["content"][0]["text"] == "x"
