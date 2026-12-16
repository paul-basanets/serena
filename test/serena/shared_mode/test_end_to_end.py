import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp import MCPError
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent

from serena.cli import TopLevelCommands
from serena.util.python_process import python_command

from .conftest import kill_server, server_pids

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets"),
    pytest.mark.timeout(120),
]


class SerenaSetup:
    """
    A Serena home and a project, for which Serena can be started like a client does it.
    """

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir
        self._num_sessions = 0
        self.home = base_dir / "home"
        self.sockets_dir = self.home / "shared"
        self.project = base_dir / "my projekt ü"
        self.context_file = base_dir / "context.yml"

        self.sockets_dir.mkdir(parents=True, mode=0o755)
        (self.home / "serena_config.yml").write_text(
            "language_backend: LSP\nweb_dashboard: false\ngui_log_window: false\ntrusted_project_path_patterns: ['**']\nprojects: []\n"
        )
        self.context_file.write_text("description: test\nprompt: ''\nsingle_project: true\n")
        self.create_project(self.project)

    @staticmethod
    def create_project(path: Path, additional_settings: str = "") -> None:
        config_dir = path / ".serena"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "project.yml").write_text(f"project_name: {path.name}-test\nlanguage_servers: []\n{additional_settings}")

    def get_stderr_path(self, session: int) -> Path:
        return self._base_dir / f"stderr{session}.txt"

    def get_server_log(self) -> str:
        return "\n".join(path.read_text() for path in (self.home / "logs").rglob("*.txt"))

    @asynccontextmanager
    async def session(self, *options: str, cwd: Path | None = None) -> AsyncIterator[Client]:
        """
        Runs ``start-mcp-server --shared`` for the duration of the context.

        :param options: additional options
        :param cwd: the current directory, by default the one that contains the project
        """
        command = python_command("-c", "from serena.cli import top_level; top_level()", "start-mcp-server", "--shared", *options)
        env = {"SERENA_HOME": str(self.home), "SERENA_USAGE_REPORTING": "false"}
        parameters = StdioServerParameters(command=command[0], args=command[1:], env=env, cwd=cwd or self._base_dir)
        stderr_path = self.get_stderr_path(self._num_sessions)
        self._num_sessions += 1
        with open(stderr_path, "w") as stderr_file:
            async with Client(stdio_client(parameters, errlog=stderr_file)) as client:
                yield client

    def project_options(self) -> list[str]:
        return ["--project", str(self.project), "--context", str(self.context_file)]


async def run_shell_command(client: Client, command: str) -> str:
    result = await client.call_tool("execute_shell_command", {"command": command})
    [content] = result.content
    assert isinstance(content, TextContent)
    return json.loads(content.text)["stdout"].strip()


async def get_server_pid(client: Client) -> int:
    return int(await run_shell_command(client, "echo $PPID"))


@pytest.fixture
def setup(socket_dir: Path) -> SerenaSetup:
    return SerenaSetup(socket_dir)


def test_sessions_of_a_project_share_a_server(setup: SerenaSetup) -> None:
    async def run() -> None:
        async with setup.session(*setup.project_options()) as a:
            async with setup.session("--project-from-cwd", "--context", str(setup.context_file), cwd=setup.project) as b:
                pid = await get_server_pid(a)
                assert await get_server_pid(b) == pid
                assert server_pids(str(setup.home)) == [pid]

    asyncio.run(run())
    assert setup.sockets_dir.stat().st_mode & 0o777 == 0o700


def _use_other_project(setup: SerenaSetup) -> list[str]:
    other_project = setup.project.with_name("other")
    setup.create_project(other_project)
    return ["--project", str(other_project), "--context", str(setup.context_file)]


def _use_other_option(setup: SerenaSetup) -> list[str]:
    return [*setup.project_options(), "--tool-timeout", "100"]


def _change_project_configuration(setup: SerenaSetup) -> list[str]:
    project_file = setup.project / ".serena" / "project.yml"
    content, num_changes = re.subn(r"^initial_prompt:.*$", "initial_prompt: changed", project_file.read_text(), flags=re.MULTILINE)
    assert num_changes == 1
    project_file.write_text(content)
    return setup.project_options()


@pytest.mark.parametrize("make_difference", [_use_other_project, _use_other_option, _change_project_configuration])
def test_sessions_with_differences_do_not_share(setup: SerenaSetup, make_difference) -> None:
    async def run() -> None:
        async with setup.session(*setup.project_options()) as a:
            async with setup.session(*make_difference(setup)) as b:
                assert await get_server_pid(a) != await get_server_pid(b)
                assert len(server_pids(str(setup.home))) == 2

    asyncio.run(run())


def test_session_continues_after_the_server_was_killed(setup: SerenaSetup) -> None:
    async def run() -> None:
        async with setup.session(*setup.project_options()) as client:
            original_pid = await get_server_pid(client)

            call = asyncio.create_task(run_shell_command(client, "sleep 30"))
            await asyncio.sleep(1)
            await asyncio.to_thread(kill_server, str(setup.home))

            with pytest.raises(MCPError, match="partly applied"):
                await asyncio.wait_for(call, timeout=5)
            new_pid = await get_server_pid(client)
            assert new_pid != original_pid
            assert server_pids(str(setup.home)) == [new_pid]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("options", "project_settings", "reason_in_stderr"),
    [
        pytest.param(["--context", "codex"], "", "codex", id="context"),
        pytest.param(["--mode", "query-projects"], "", None, id="mode"),
        pytest.param(["--agent-interface", "REPL", "--mode", "ext-readonly"], "", None, id="REPL"),
        pytest.param([], "fixed_tools: [activate_project, read_file]\n", None, id="tool"),
    ],
)
def test_runs_unshared_if_the_project_can_change(
    setup: SerenaSetup, options: list[str], project_settings: str, reason_in_stderr: str | None
) -> None:
    setup.create_project(setup.project, project_settings)

    async def run() -> None:
        async with setup.session(*setup.project_options(), *options) as client:
            assert (await client.list_tools()).tools
            assert server_pids(str(setup.home)) == []

    asyncio.run(run())
    stderr = setup.get_stderr_path(0).read_text()
    assert "Serena runs unshared" in stderr
    if reason_in_stderr is not None:
        assert reason_in_stderr in stderr
    else:
        assert "other projects can be accessed" in setup.get_server_log()


def test_runs_unshared_without_a_project(setup: SerenaSetup, socket_dir: Path) -> None:
    directory = socket_dir / "no project"
    directory.mkdir()

    async def run() -> None:
        async with setup.session("--project-from-cwd", "--context", str(setup.context_file), cwd=directory) as client:
            assert (await client.list_tools()).tools
            assert server_pids(str(setup.home)) == []

    asyncio.run(run())
    assert "Serena runs unshared: there is no project" in setup.get_stderr_path(0).read_text()


def test_project_files_are_not_imported(setup: SerenaSetup) -> None:
    for module in ("filelock", "click"):
        (setup.project / f"{module}.py").write_text("raise RuntimeError('project file executed')\n")

    async def run() -> None:
        async with setup.session(*setup.project_options(), cwd=setup.project) as client:
            assert server_pids(str(setup.home)) == [await get_server_pid(client)]

    asyncio.run(run())


def test_shared_needs_stdio() -> None:
    result = CliRunner().invoke(TopLevelCommands.start_mcp_server, ["--shared", "--transport", "sse"])

    assert result.exit_code == 2
    assert "stdio" in result.output
