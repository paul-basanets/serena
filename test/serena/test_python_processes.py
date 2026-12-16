"""
Tests for the Python processes started by Serena. Their current directory is typically the user's project, whose files
must not be executed just because they share the name of a module.
"""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from flask import Flask

from serena.agent import DashboardManager
from serena.dashboard.dashboard_api import SerenaDashboardAPI
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from serena.dashboard.dashboard_viewer import open_url_in_browser
from serena.project_server import ProjectServer


class ProcessProbe:
    """
    Makes a project the current directory which contains files named like modules, and records whether a process started
    there executes such a file or reaches its purpose. The latter is intercepted, such that no window, tray icon or
    browser is opened.
    """

    PROJECT_FILE_EXECUTED = "project file executed"
    PURPOSE_REACHED = "purpose reached"

    _SHADOWED_MODULES = ("filelock", "multiprocessing", "psutil", "webbrowser")

    def __init__(self, base_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._base_dir = base_dir
        self._outcome_file = base_dir / "outcome.txt"

        # create the project with the files that must not be executed
        self.project_dir = base_dir / "project"
        self.project_dir.mkdir()
        for module_name in self._SHADOWED_MODULES:
            (self.project_dir / f"{module_name}.py").write_text(self._recording_code(self.PROJECT_FILE_EXECUTED))
        monkeypatch.chdir(self.project_dir)
        monkeypatch.setenv("SERENA_HOME", str(base_dir / "serena_home"))

        # intercept the GUI, which the dashboard's processes import
        stubs_dir = base_dir / "stubs"
        stubs_dir.mkdir()
        (stubs_dir / "webview.py").write_text(self._recording_code(self.PURPOSE_REACHED))
        monkeypatch.setenv("PYTHONPATH", str(stubs_dir))

        # intercept the browser
        browser_script = base_dir / "browser.py"
        browser_script.write_text(self._recording_code(self.PURPOSE_REACHED))
        monkeypatch.setenv("BROWSER", f"{Path(sys.executable).as_posix()} {browser_script.as_posix()} %s")

    def _recording_code(self, outcome: str) -> str:
        return f"open({str(self._outcome_file)!r}, 'w').write({outcome!r})\nraise SystemExit(0)\n"

    def run_in_new_process(self, code: str) -> str:
        """
        Runs code in the way Serena itself is run, i.e. as a script that is located outside the project, and waits for
        the processes it has started, which are to be given the chance to execute a project file.

        :param code: the code to run
        :return: the output
        """
        script = self._base_dir / "script.py"
        script.write_text(f"{code}\nimport psutil\npsutil.wait_procs(psutil.Process().children(), timeout=5)\n")
        env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
        result = subprocess.run([sys.executable, str(script)], check=False, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def has_outcome(self) -> bool:
        return self._outcome_file.exists() and self._outcome_file.stat().st_size > 0

    def await_outcome(self, timeout: float = 30) -> str:
        deadline = time.monotonic() + timeout
        while not self.has_outcome():
            assert time.monotonic() < deadline, "The started process has neither executed a project file nor reached its purpose"
            time.sleep(0.05)
        return self._outcome_file.read_text()


@pytest.fixture
def process_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProcessProbe:
    return ProcessProbe(tmp_path, monkeypatch)


def test_opening_the_browser_does_not_execute_project_files(process_probe: ProcessProbe) -> None:
    open_url_in_browser("http://localhost:1/dashboard/", use_subprocess=True)

    assert process_probe.await_outcome() == ProcessProbe.PURPOSE_REACHED


def test_starting_the_tray_manager_does_not_execute_project_files(process_probe: ProcessProbe, monkeypatch: pytest.MonkeyPatch) -> None:
    # disregard a tray manager that is already running on this machine
    monkeypatch.setattr(SerenaDashboardTrayManager, "is_running", process_probe.has_outcome)

    SerenaDashboardTrayManager.ensure_running()

    assert process_probe.await_outcome() == ProcessProbe.PURPOSE_REACHED


@pytest.mark.skipif(not DashboardManager.Mode.WEBVIEW.is_supported(), reason="the dashboard window is not supported on this platform")
def test_starting_the_dashboard_window_does_not_execute_project_files(process_probe: ProcessProbe) -> None:
    manager = DashboardManager(port=1, host_listen_address="127.0.0.1", open_dashboard_on_launch=False, mode_str="app")

    try:
        assert process_probe.await_outcome() == ProcessProbe.PURPOSE_REACHED
    finally:
        manager.shutdown()


@pytest.mark.skipif(not DashboardManager.Mode.WEBVIEW.is_supported(), reason="the dashboard window is not supported on this platform")
def test_failure_of_the_dashboard_window_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "webview.py").write_text("raise RuntimeError('there is no window')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    serena_home = tmp_path / "home"
    monkeypatch.setenv("SERENA_HOME", str(serena_home))

    manager = DashboardManager(port=1, host_listen_address="127.0.0.1", open_dashboard_on_launch=False, mode_str="app")

    try:
        deadline = time.monotonic() + 30
        while not any("there is no window" in log_file.read_text() for log_file in (serena_home / "logs").rglob("*.txt")):
            assert time.monotonic() < deadline, "The failure was not logged"
            time.sleep(0.05)
    finally:
        manager.shutdown()


def _run_dashboard_api(_: pytest.MonkeyPatch) -> None:
    SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=MagicMock()).run(port=1)


def _run_project_server(_: pytest.MonkeyPatch) -> None:
    server = ProjectServer.__new__(ProjectServer)  # without the agent
    server._app, server._host, server._port = Flask(__name__), "127.0.0.1", 1
    server.run()


def _run_tray_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    for gui_module in ("AppKit", "pystray"):
        monkeypatch.setitem(sys.modules, gui_module, MagicMock())
    monkeypatch.setattr("serena.dashboard.dashboard_tray_manager.create_tray_icon", MagicMock())
    SerenaDashboardTrayManager().run()


@pytest.mark.parametrize("run_server", [_run_dashboard_api, _run_project_server, _run_tray_manager])
def test_web_servers_do_not_load_environment_variables_from_the_project(
    run_server: Callable[[pytest.MonkeyPatch], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a variable like PYTHONPATH, the project could otherwise have its files executed by the processes that are started later."""
    variable = "SERENA_TEST_VARIABLE_OF_THE_PROJECT"
    for file_name in (".env", ".flaskenv"):
        (tmp_path / file_name).write_text(f"{variable}=1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(variable, "")  # makes monkeypatch restore the original state
    monkeypatch.delenv(variable)
    is_serving = threading.Event()
    monkeypatch.setattr("werkzeug.serving.run_simple", lambda *args, **kwargs: is_serving.set())

    run_server(monkeypatch)

    assert is_serving.wait(timeout=10)
    assert os.environ.get(variable) is None


def test_searching_files_does_not_execute_project_files(process_probe: ProcessProbe) -> None:
    output = process_probe.run_in_new_process(
        """
from serena.project import FileCollection, FileProxy, search_files

class InMemoryFile(FileProxy):
    def is_glob_supported(self):
        return True

    def get_contents(self):
        return "some match"

    def get_relative_path(self):
        return "file.txt"

print(len(search_files(FileCollection([InMemoryFile()]), "match")))
"""
    )

    assert output.strip() == "1"
    assert not process_probe.has_outcome()


def test_indexing_a_project_does_not_execute_project_files(process_probe: ProcessProbe) -> None:
    project_config_dir = process_probe.project_dir / ".serena"
    project_config_dir.mkdir()
    (project_config_dir / "project.yml").write_text("project_name: test\nlanguage_servers: []\n")

    output = process_probe.run_in_new_process(
        f"from serena.cli import top_level\ntop_level(['project', 'index', {str(process_probe.project_dir)!r}], standalone_mode=False)"
    )

    assert "Indexed files" in output
    assert not process_probe.has_outcome()
