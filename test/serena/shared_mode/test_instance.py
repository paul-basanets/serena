import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest

from serena.shared_mode.connection import SharedConnection
from serena.shared_mode.instance import SharedInstance, SharedServerStartError

from .conftest import kill_server, server_pids, toy_server_command

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets"),
    pytest.mark.timeout(60),
]


@contextmanager
def _listening(socket_path: str, close_connections: bool) -> Iterator[None]:
    """
    Listens on the socket without ever greeting a client.

    :param close_connections: whether to close accepted connections at once instead of keeping them open
    """
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    listener.listen()
    connections = []

    def accept() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            if close_connections:
                connection.close()
            else:
                connections.append(connection)

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield
    finally:
        listener.close()
        for connection in connections:
            connection.close()


def test_second_client_uses_the_running_server(socket_path: str) -> None:
    SharedInstance(socket_path, toy_server_command(socket_path)).connect()
    SharedInstance(socket_path, toy_server_command(socket_path)).connect()

    assert len(server_pids(socket_path)) == 1


def test_simultaneous_clients_start_one_server(socket_path: str) -> None:
    num_clients = 5
    barrier = threading.Barrier(num_clients)

    def connect(_: int) -> SharedConnection:
        instance = SharedInstance(socket_path, toy_server_command(socket_path))
        barrier.wait()
        return instance.connect()

    with ThreadPoolExecutor(num_clients) as executor:
        connections = list(executor.map(connect, range(num_clients)))

    assert len(connections) == num_clients
    assert len(server_pids(socket_path)) == 1


def test_killed_server_is_replaced(socket_path: str) -> None:
    instance = SharedInstance(socket_path, toy_server_command(socket_path))
    instance.connect()
    [original_pid] = server_pids(socket_path)

    kill_server(socket_path)
    assert Path(socket_path).exists()
    instance.connect()

    [new_pid] = server_pids(socket_path)
    assert new_pid != original_pid


def test_deleted_socket_folder_is_replaced_by_a_private_one(socket_dir: Path) -> None:
    folder = socket_dir / "sockets"
    socket_path = str(folder / "s.sock")

    SharedInstance(socket_path, toy_server_command(socket_path)).connect()

    assert folder.stat().st_mode & 0o777 == 0o700


def test_failing_server_is_reported_quickly(socket_path: str) -> None:
    instance = SharedInstance(socket_path, [sys.executable, "-c", "raise SystemExit(1)"])

    start = time.monotonic()
    with pytest.raises(SharedServerStartError):
        instance.connect()

    assert time.monotonic() - start < 5


def test_server_that_closes_without_greeting_is_replaced(socket_path: str) -> None:
    with _listening(socket_path, close_connections=True):
        SharedInstance(socket_path, toy_server_command(socket_path)).connect()

        assert len(server_pids(socket_path)) == 1


def test_unresponsive_server_is_not_replaced(socket_path: str) -> None:
    with _listening(socket_path, close_connections=False):
        with pytest.raises(SharedServerStartError):
            SharedInstance(socket_path, toy_server_command(socket_path), start_timeout=1).connect()

        assert server_pids(socket_path) == []


def test_server_survives_a_kill_of_the_starting_process_tree(socket_path: str) -> None:
    code = f"""
import time
from serena.shared_mode.instance import SharedInstance

connection = SharedInstance({socket_path!r}, {toy_server_command(socket_path)!r}).connect()
print("connected", flush=True)
time.sleep(60)
"""
    starter = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert starter.stdout is not None
    assert starter.stdout.readline() == "connected\n"
    [pid] = [p for p in server_pids(socket_path) if p != starter.pid]

    starter_process = psutil.Process(starter.pid)
    for process in [*starter_process.children(recursive=True), starter_process]:
        process.kill()
    starter.communicate()
    time.sleep(0.5)

    os.kill(pid, 0)
    SharedInstance(socket_path, toy_server_command(socket_path)).connect()
    assert server_pids(socket_path) == [pid]
