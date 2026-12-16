import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from serena.shared_mode.connection import SharedConnection

from .conftest import RawClient, await_toy_calls, toy_server_command, wait_until

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets"),
    pytest.mark.timeout(60),
]

ServerStarter = Callable[..., subprocess.Popen]


@pytest.fixture
def start_server(socket_path: str) -> Iterator[ServerStarter]:
    processes: list[subprocess.Popen] = []

    def start(await_socket: bool = True, max_open_files: int | None = None, **timeouts: float) -> subprocess.Popen:
        command = toy_server_command(socket_path, **timeouts)
        if max_open_files is not None:
            command = ["sh", "-c", f'ulimit -n {max_open_files}; exec "$@"', "sh", *command]
        process = subprocess.Popen(command)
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

    client_a.start_call(1, "slow", seconds=2)
    await_toy_calls(socket_path, 1)
    client_a.close()

    start_time = time.monotonic()
    client_b.start_call(1, "echo", text="b")
    assert client_b.result(1) == "b"
    assert time.monotonic() - start_time < 1
    time.sleep(2.5)
    client_b.start_call(2, "echo", text="b")
    assert client_b.result(2) == "b"


def test_malformed_line_does_not_end_the_connection(start_server: ServerStarter, socket_path: str) -> None:
    start_server()
    client = RawClient(socket_path)

    client.connection.send(b"not json\n")
    client.start_call(1, "echo", text="x")

    assert client.result(1) == "x"


def test_answer_that_cannot_be_encoded_becomes_an_error(start_server: ServerStarter, socket_path: str) -> None:
    start_server()
    client = RawClient(socket_path)

    client.start_call(1, "unencodable")
    client.start_call(2, "echo", text="x")

    answers = [json.loads(client.connection.receive()) for _ in range(2)]
    [error] = [answer["error"] for answer in answers if answer["id"] == 1]
    assert "could not be encoded" in error["message"]
    assert [answer["id"] for answer in answers if "result" in answer] == [2]


def test_running_out_of_files_does_not_end_the_server(start_server: ServerStarter, socket_path: str) -> None:
    server = start_server(max_open_files=40)
    client = RawClient(socket_path)

    # connect until the server cannot accept any more clients
    other_connections = []
    with pytest.raises(OSError):
        for _ in range(40):
            other_connections.append(SharedConnection.open(socket_path, timeout=1))
    for connection in other_connections:
        connection.close()

    wait_until(lambda: _is_listening(socket_path))
    client.start_call(1, "echo", text="x")
    assert client.result(1) == "x"
    assert server.poll() is None


def test_long_call_does_not_count_as_a_freeze(start_server: ServerStarter, socket_path: str) -> None:
    start_server(freeze_timeout=3)
    client = RawClient(socket_path)

    client.start_call(1, "slow", seconds=5)

    assert client.result(1) == "done"


def test_stops_after_the_last_client_has_left(start_server: ServerStarter, socket_path: str) -> None:
    server = start_server(idle_timeout=1)
    client = RawClient(socket_path)

    time.sleep(2)
    assert server.poll() is None

    client.close()
    assert server.wait(timeout=5) == 0
    assert not Path(socket_path).exists()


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
