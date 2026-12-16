import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from serena.config.serena_config import AgentInterface, ModeSelectionDefinition, ModeSelectionDefinitionWithAddedModes, SerenaConfig
from serena.config.serena_paths import SerenaPaths
from serena.shared_mode.launcher import InstalledBuild, SharedInstanceKey, SharedModeLauncher

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shared mode needs Unix sockets")

BUILD = InstalledBuild("1.0", None, [])


def build_from_git(commit: str, version: str, url: str) -> InstalledBuild:
    return InstalledBuild(version, json.dumps({"url": url, "vcs_info": {"vcs": "git", "commit_id": commit}}), [Path(url)])


def test_build_from_git_is_identified_by_commit() -> None:
    build = build_from_git("abc", "1.0", "/install1")

    assert build.get_id() == build_from_git("abc", "1.1", "/install2").get_id()
    assert build.get_id() != build_from_git("abd", "1.0", "/install1").get_id()


@pytest.mark.parametrize(
    "direct_url",
    [
        pytest.param(None, id="package index"),
        pytest.param({"url": "file:///serena.whl", "archive_info": {}}, id="archive"),
        pytest.param({"url": "file:///checkout", "dir_info": {"editable": True}}, id="checkout"),
    ],
)
def test_other_builds_are_identified_by_their_files(tmp_path: Path, direct_url: dict[str, Any] | None) -> None:
    def install(name: str, code: str) -> InstalledBuild:
        package_dir = tmp_path / name / "package"
        (package_dir / "__pycache__").mkdir(parents=True)
        (package_dir / "module.py").write_text(code)
        (package_dir / "__pycache__" / "module.pyc").write_text(f"compiled in {name}")
        return InstalledBuild("1.0", None if direct_url is None else json.dumps(direct_url), [package_dir])

    build = install("a", "x = 1")

    assert build.get_id() == install("b", "x = 1").get_id()
    assert build.get_id() != install("c", "x = 2").get_id()


class Setup:
    """
    A Serena home with a configuration, and a project.
    """

    def __init__(self, base_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = base_dir / "home"
        self.root = base_dir / "project"
        self.context_file = base_dir / "context.yml"
        self.global_mode_file = base_dir / "global_mode.yml"
        self.project_mode_file = base_dir / "project_mode.yml"
        self.config_file = self.home / SerenaConfig.CONFIG_FILE
        self.project_file = self.root / ".serena" / "project.yml"
        self.start_options = ["--context", str(self.context_file)]

        self.project_file.parent.mkdir(parents=True)
        self.project_file.write_text(f"project_name: test\nlanguage_servers: []\nadded_modes: ['{self.project_mode_file}']\n")
        for file in (self.context_file, self.global_mode_file, self.project_mode_file):
            file.write_text("prompt: ''\n")
        self.home.mkdir()
        self.config_file.write_text(f"tool_timeout: 100\ndefault_modes: ['{self.global_mode_file}']\nprojects: []\n")

        self._monkeypatch = monkeypatch
        self.use_home(self.home)
        self._load_config()  # completes the files

    def use_home(self, home: Path) -> None:
        for attribute, path in {
            "serena_user_home_dir": home,
            "user_contexts_dir": home / "contexts",
            "user_modes_dir": home / "modes",
            "user_prompt_templates_dir": home / "prompt_templates",
            "shared_instances_dir": home / "shared",
        }.items():
            self._monkeypatch.setattr(SerenaPaths(), attribute, str(path))

    def _load_config(self) -> SerenaConfig:
        config = SerenaConfig.from_config_file()
        config.get_registered_project(str(self.root), autoregister=True)
        return config

    def get_digest(self) -> str:
        return SharedInstanceKey(str(self.root), self.start_options, self._load_config(), BUILD).get_digest()

    def replace_in_config(self, old: str, new: str) -> None:
        content = self.config_file.read_text()
        assert old in content
        self.config_file.write_text(content.replace(old, new))

    def add_file(self, *path: str) -> None:
        file = self.home.joinpath(*path)
        file.parent.mkdir()
        file.write_text("prompt: ''\n")


@pytest.fixture
def setup(socket_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    return Setup(socket_dir, monkeypatch)


def test_key_is_stable(setup: Setup) -> None:
    digest = setup.get_digest()
    assert len(digest) == 16
    assert setup.get_digest() == digest

    setup.replace_in_config("projects:\n", "projects:\n- /some/other/project\n")
    assert setup.get_digest() == digest

    setup.add_file("modes", ".DS_Store")
    assert setup.get_digest() == digest


def _change_root(setup: Setup) -> None:
    setup.root = setup.root.rename(setup.root.with_name("project2"))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_change_root, id="project root"),
        pytest.param(lambda s: s.start_options.extend(["--tool-timeout", "5"]), id="start option"),
        pytest.param(lambda s: s.replace_in_config("tool_timeout: 100", "tool_timeout: 101"), id="serena_config.yml"),
        pytest.param(lambda s: s.project_file.write_text("project_name: test2\nlanguage_servers: []\n"), id="project.yml"),
        pytest.param(lambda s: s.project_file.with_name("project.local.yml").write_text("initial_prompt: x\n"), id="project.local.yml"),
        pytest.param(lambda s: s.add_file("contexts", "x.yml"), id="user context"),
        pytest.param(lambda s: s.add_file("modes", "x.yml"), id="user mode"),
        pytest.param(lambda s: s.add_file("prompt_templates", "x.yml"), id="user prompt template"),
        pytest.param(lambda s: s.context_file.write_text("prompt: x\n"), id="file in start options"),
        pytest.param(lambda s: s.global_mode_file.write_text("prompt: x\n"), id="mode file in serena_config.yml"),
        pytest.param(lambda s: s.project_mode_file.write_text("prompt: x\n"), id="mode file in project.yml"),
    ],
)
def test_key_changes_with(setup: Setup, change: Callable[[Setup], object]) -> None:
    digest = setup.get_digest()

    change(setup)

    assert setup.get_digest() != digest


def get_obstacle(
    project: object,
    context: str = "claude-code",
    mode_selection: ModeSelectionDefinition | None = None,
    agent_interface: AgentInterface | None = None,
) -> str | None:
    return SharedModeLauncher(None if project is None else str(project), context, mode_selection, agent_interface, []).get_obstacle()


QUERY_MODE = ModeSelectionDefinitionWithAddedModes(added_modes=["query-projects"])
EXT_MODE = ModeSelectionDefinitionWithAddedModes(added_modes=["ext-readonly"])


def test_existing_project_can_be_shared(setup: Setup) -> None:
    assert get_obstacle(setup.root) is None
    assert get_obstacle("test") is None  # the project's name, which is known by now
    assert get_obstacle(setup.root, mode_selection=EXT_MODE) is None  # it only concerns the REPL


def _get_obstacle_with_invalid_project_file(setup: Setup, _: pytest.MonkeyPatch) -> str | None:
    setup.project_file.write_text("a: [")
    return get_obstacle(setup.root)


def _get_obstacle_on_windows(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> str | None:
    monkeypatch.setattr(sys, "platform", "win32")
    return get_obstacle(setup.root)


def _get_obstacle_with_long_home_path(setup: Setup, _: pytest.MonkeyPatch) -> str | None:
    home = setup.home.with_name("x" * (100 - len(str(setup.home.parent)) - 1))
    assert len(str(home)) == 100
    setup.use_home(setup.home.rename(home))
    return get_obstacle(setup.root)


def _get_obstacle_with_unusable_sockets_dir(setup: Setup, _: pytest.MonkeyPatch) -> str | None:
    (setup.home / "shared").write_text("a file instead of a folder")
    return get_obstacle(setup.root)


@pytest.mark.parametrize(
    ("get_actual_obstacle", "expected_text"),
    [
        pytest.param(lambda s, _: get_obstacle(None), "no project", id="no project"),
        pytest.param(lambda s, _: get_obstacle("unknown"), "unknown", id="unknown project name"),
        pytest.param(_get_obstacle_with_invalid_project_file, "", id="invalid project.yml"),
        pytest.param(lambda s, _: get_obstacle(s.root, context="codex"), "codex", id="context"),
        pytest.param(lambda s, _: get_obstacle(s.root, mode_selection=QUERY_MODE), "other projects", id="mode for other projects"),
        pytest.param(
            lambda s, _: get_obstacle(s.root, mode_selection=EXT_MODE, agent_interface=AgentInterface.REPL),
            "other projects",
            id="REPL mode for other projects",
        ),
        pytest.param(_get_obstacle_on_windows, "Windows", id="Windows"),
        pytest.param(_get_obstacle_with_long_home_path, "too long", id="long home path"),
        pytest.param(_get_obstacle_with_unusable_sockets_dir, "shared", id="unusable folder for the sockets"),
    ],
)
def test_obstacles(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    get_actual_obstacle: Callable[[Setup, pytest.MonkeyPatch], str | None],
    expected_text: str,
) -> None:
    obstacle = get_actual_obstacle(setup, monkeypatch)

    assert obstacle
    assert expected_text in obstacle
