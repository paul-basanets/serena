import json
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from serena.shared_mode.connection import SharedConnection

TOY_SERVER = str(Path(__file__).parent / "toy_server.py")


def wait_until(condition: Callable[[], bool], timeout: float = 10) -> None:
    """
    Waits for a condition and fails if it does not hold in time.
    """
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "The expected condition was not reached in time"
        time.sleep(0.01)


def _command_lines() -> Iterator[tuple[int, list[str]]]:
    for process in psutil.process_iter():
        try:
            yield process.pid, process.cmdline()
        except psutil.Error:
            continue


def server_pids(marker: str) -> list[int]:
    """
    :param marker: a text in the command lines of the servers in question, e.g. the folder of their socket
    :return: the ids of the running shared servers
    """
    result = []
    for pid, args in _command_lines():
        command_line = " ".join(args)
        is_server = TOY_SERVER in command_line or "--shared-socket" in command_line
        if marker in command_line and is_server and "serena.shared_mode.relay" not in command_line:
            result.append(pid)
    return result


def relay_pids(marker: str) -> list[int]:
    """
    :param marker: a text in the command lines of the relays in question, e.g. the folder of their socket
    :return: the ids of the running relays
    """
    return [pid for pid, args in _command_lines() if "serena.shared_mode.relay" in args and marker in " ".join(args)]


def kill_server(marker: str, relay_logs: Iterable[Path] = ()) -> None:
    """
    Kills the running shared server and waits until it is gone.

    :param marker: a text in the command line of the server, e.g. the folder of its socket
    :param relay_logs: the files with the stderr output of the relays that are connected to the server,
        which are also awaited to have noticed the loss. A request sent before that would be answered as a lost call.
    """
    [pid] = server_pids(marker)
    process = psutil.Process(pid)
    process.kill()
    process.wait(timeout=10)
    await_loss_of_server(relay_logs)


def await_loss_of_server(relay_logs: Iterable[Path]) -> None:
    """
    Waits until relays have noticed that their server is gone.

    :param relay_logs: the files with the stderr output of the relays
    """
    for relay_log in relay_logs:
        wait_until(lambda log_file=relay_log: "Serena's shared server has stopped." in log_file.read_text())


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    """
    A new folder whose path is short enough for a socket, which pytest's temporary folders are not on macOS.
    At the end, all processes that have the folder in their command line are killed.
    """
    path = Path(tempfile.mkdtemp(prefix="serena-", dir="/tmp"))
    try:
        yield path
    finally:
        for pid, args in _command_lines():
            if str(path) in " ".join(args):
                try:
                    psutil.Process(pid).kill()
                except psutil.Error:
                    pass
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def socket_path(socket_dir: Path) -> str:
    return str(socket_dir / "s.sock")


def toy_server_command(socket_path: str, idle_timeout: float = 600, freeze_timeout: float = 60) -> list[str]:
    return [sys.executable, TOY_SERVER, socket_path, str(idle_timeout), str(freeze_timeout)]


def await_toy_calls(socket_path: str, number: int) -> None:
    """
    Waits until the given number of calls have started in the toy server since the beginning of the test.
    """
    calls_file = Path(socket_path + ".calls")
    wait_until(lambda: calls_file.exists() and calls_file.stat().st_size >= number)


class RawClient:
    """
    A client that is connected to a shared server without a relay, using the older protocol with its handshake.
    """

    def __init__(self, socket_path: str) -> None:
        self.connection = SharedConnection.open(socket_path, timeout=10)
        self._send(
            id="handshake",
            method="initialize",
            params={"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "raw", "version": "1"}},
        )
        self._receive_answer("handshake")
        self._send(method="notifications/initialized")

    def _send(self, **message: Any) -> None:
        self.connection.send(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def _receive_answer(self, request_id: int | str) -> dict[str, Any]:
        while line := self.connection.receive():
            message = json.loads(line)
            if message.get("id") == request_id and "method" not in message:
                return message
        raise ConnectionError("The connection ended before the answer")

    def start_call(self, request_id: int | str, tool: str, **arguments: Any) -> None:
        self._send(id=request_id, method="tools/call", params={"name": tool, "arguments": arguments})

    def result(self, request_id: int | str) -> str:
        """
        :return: the text with which the given call was answered
        """
        return self._receive_answer(request_id)["result"]["content"][0]["text"]

    def close(self) -> None:
        self.connection.close()
