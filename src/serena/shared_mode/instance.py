# SPDX-License-Identifier: GPL-3.0-or-later

import os
import select
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from filelock import FileLock

from serena.shared_mode.connection import SharedConnection
from serena.util.python_process import python_command


class SharedServerStartError(Exception):
    """
    The failure to obtain a shared server that accepts connections. The message is an elliptical phrase stating the reason.
    """


class SharedInstance:
    """
    The shared server that belongs to a socket, which is started when it is needed and not running.
    Once started, it is independent of the process that started it.
    """

    START_TIMEOUT_SECONDS = 15.0
    _RETRY_INTERVAL_SECONDS = 0.05

    _STARTER_CODE = (
        "import subprocess, sys; N = subprocess.DEVNULL; "
        "subprocess.Popen(sys.argv[2:], stdin=N, stdout=N, stderr=N, start_new_session=True, pass_fds=[int(sys.argv[1])])"
    )
    """
    code which starts a command, given as the arguments after the file descriptor to pass on to it
    """

    def __init__(
        self,
        socket_path: str,
        server_command: Sequence[str],
        server_dir: str | None = None,
        start_timeout: float = START_TIMEOUT_SECONDS,
    ) -> None:
        """
        :param socket_path: the path of the server's socket
        :param server_command: the command which starts a server on that socket
        :param server_dir: the folder in which the command is run; by default, the current one
        :param start_timeout: the time in seconds within which a connection must be available,
            including the time during which other processes are starting the server
        """
        self._socket_path = socket_path
        self._server_command = server_command
        self._server_dir = server_dir
        self._start_timeout = start_timeout

    @staticmethod
    def create_lock(socket_path: str, timeout: float) -> FileLock:
        """
        Creates the lock to be held when starting a server on a socket and when removing the socket's file.
        This also creates the socket's folder, if necessary, such that only the user can access it.

        :param socket_path: the path of the socket
        :param timeout: the time in seconds to wait for the lock
        """
        os.makedirs(os.path.dirname(socket_path), mode=0o700, exist_ok=True)
        return FileLock(socket_path + ".lock", timeout=timeout)

    def connect(self) -> SharedConnection:
        """
        Connects to the server, starting it if it is not running.
        Any number of processes can do this at the same time; they end up with the same server.

        :return: the connection
        :raises SharedServerStartError: if no connection could be obtained
        """
        deadline = time.monotonic() + self._start_timeout
        try:
            with self.create_lock(self._socket_path, self._start_timeout):
                try:
                    return self._open_connection(deadline)
                except TimeoutError:
                    raise  # there is a server, which must not be replaced
                except OSError:
                    return self._start_server(deadline)
        except (TimeoutError, subprocess.TimeoutExpired) as e:
            raise SharedServerStartError(f"the server was not ready within {self._start_timeout:g} seconds") from e
        except OSError as e:
            raise SharedServerStartError(f"the server could not be started ({e})") from e

    def _open_connection(self, deadline: float) -> SharedConnection:
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            raise TimeoutError
        return SharedConnection.open(self._socket_path, remaining_time)

    def _start_server(self, deadline: float) -> SharedConnection:
        with self._server_process(deadline) as exit_signal:
            while True:
                has_exited = bool(select.select([exit_signal], [], [], self._RETRY_INTERVAL_SECONDS)[0])
                try:
                    # even if the server has exited, it may have done so in favour of another one
                    return self._open_connection(deadline)
                except TimeoutError:
                    raise
                except OSError as e:
                    if has_exited:
                        raise SharedServerStartError("the server exited while it was starting") from e

    @contextmanager
    def _server_process(self, deadline: float) -> Iterator[int]:
        """
        Starts the server such that it outlives this process, even if this process' entire process tree is killed.

        :return: a context manager providing a file descriptor that becomes readable once the server has exited
        """
        # the server holds the write end for as long as it runs. Unlike a check of its process id, this also works
        # where nothing collects the exited processes, e.g. in containers.
        read_end, write_end = os.pipe()
        try:
            try:
                # start the server through a process that exits at once, which removes it from this process' tree
                subprocess.run(
                    python_command("-c", self._STARTER_CODE, str(write_end), *self._server_command),
                    check=False,
                    cwd=self._server_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=[write_end],
                    timeout=max(deadline - time.monotonic(), 0),
                )
            finally:
                os.close(write_end)
            yield read_end
        finally:
            os.close(read_end)
