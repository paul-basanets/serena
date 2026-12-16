import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from serena.shared_mode.connection import SharedConnection

from .conftest import RawClient, toy_server_command, wait_until

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets"),
    pytest.mark.timeout(60),
]

ServerStarter = Callable[..., subprocess.Popen]


@pytest.fixture
def start_server(socket_path: str) -> Iterator[ServerStarter]:
    processes: list[subprocess.Popen] = []

    def start(idle_timeout: float | None = None, await_socket: bool = True) -> subprocess.Popen:
        process = subprocess.Popen(toy_server_command(socket_path, idle_timeout))
        processes.append(process)
        if await_socket:
            wait_until(lambda: _is_listening(socket_path))
        return process

    yield start

    for process in processes:
        process.kill()
        process.wait()


def _is_listening(socket_path: str) -> bool:
    try:
        SharedConnection.open(socket_path, timeout=5).close()
    except OSError:
        return False
    return True


def test_connections_with_equal_request_ids_get_their_own_answers(start_server: ServerStarter, socket_path: str) -> None:
    start_server()
    client_a, client_b = RawClient(socket_path), RawClient(socket_path)

    client_a.start_call(1, "echo", text="a")
    client_b.start_call(1, "echo", text="b")

    assert client_a.result(1) == "a"
    assert client_b.result(1) == "b"


def test_client_lost_during_a_call_does_not_affect_others(start_server: ServerStarter, socket_path: str) -> None:
    start_server()
    client_a, client_b = RawClient(socket_path), RawClient(socket_path)

    client_a.start_call(1, "slow", seconds=1)
    client_a.close()

    client_b.start_call(1, "echo", text="b")
    assert client_b.result(1) == "b"
    time.sleep(1.5)
    client_b.start_call(2, "echo", text="b")
    assert client_b.result(2) == "b"


def test_malformed_line_does_not_end_the_connection(start_server: ServerStarter, socket_path: str) -> None:
    start_server()
    client = RawClient(socket_path)

    client.connection.send(b"not json\n")
    client.start_call(1, "echo", text="x")

    assert client.result(1) == "x"


def test_stops_after_the_last_client_has_left(start_server: ServerStarter, socket_path: str) -> None:
    server = start_server(idle_timeout=1)
    client = RawClient(socket_path)

    time.sleep(2)
    assert server.poll() is None

    client.close()
    assert server.wait(timeout=5) == 0


def test_stops_after_a_client_was_lost_during_a_call(start_server: ServerStarter, socket_path: str) -> None:
    server = start_server(idle_timeout=1)
    client = RawClient(socket_path)

    client.start_call(1, "slow", seconds=1)
    client.close()

    assert server.wait(timeout=5) == 0


def test_second_server_gives_way(start_server: ServerStarter, socket_path: str) -> None:
    start_server()

    second_server = start_server(await_socket=False)

    assert second_server.wait(timeout=5) == 0
    client = RawClient(socket_path)
    client.start_call(1, "echo", text="x")
    assert client.result(1) == "x"


def test_stops_if_no_client_ever_connects(start_server: ServerStarter, socket_path: str) -> None:
    server = start_server(idle_timeout=1, await_socket=False)
    wait_until(Path(socket_path).exists)

    assert server.wait(timeout=5) == 0
