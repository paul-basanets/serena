# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import logging
import os
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from importlib.metadata import distribution
from pathlib import Path
from typing import Any, NoReturn

from serena.config.context_mode import SerenaAgentContext, looks_like_yaml_path
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.config.serena_paths import SerenaPaths
from serena.shared_mode.relay import RelayArguments
from serena.util.python_process import python_command
from serena.util.yaml import load_yaml

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class InstalledBuild:
    """
    An installation of Serena.
    """

    version: str
    direct_url_json: str | None
    """
    the content of the installation's ``direct_url.json`` (PEP 610), which exists unless it is from a package index
    """
    package_dirs: Sequence[Path]
    """
    the folders of the installed packages
    """

    @classmethod
    def current(cls) -> "InstalledBuild":
        """
        :return: the installation that is running
        """
        serena_distribution = distribution("serena-agent")
        packages_dir = Path(__file__).parents[2]
        return cls(
            version=serena_distribution.version,
            direct_url_json=serena_distribution.read_text("direct_url.json"),
            package_dirs=[packages_dir / name for name in ("interprompt", "serena", "solidlsp")],
        )

    def get_id(self) -> str:
        """
        :return: an identifier that differs between installations with different code. It does not depend on the location,
            because tools like uvx can install the same code repeatedly.
        """
        direct_url = json.loads(self.direct_url_json) if self.direct_url_json else {}
        if "vcs_info" in direct_url:
            return f"commit {direct_url['vcs_info']['commit_id']}"
        elif "dir_info" in direct_url:
            return f"version {self.version}, last changed at {self._get_last_change()}"
        else:
            return f"version {self.version}"

    def _get_last_change(self) -> int:
        """
        :return: the time in nanoseconds at which the newest source file was modified
        """
        return max(
            (
                path.stat().st_mtime_ns
                for package_dir in self.package_dirs
                for path in package_dir.rglob("*")
                if "__pycache__" not in path.parts and path.is_file()
            ),
            default=0,
        )


class SharedInstanceKey:
    """
    Identifies the sessions that can share a server, i.e. the ones for which a server of their own would behave identically.
    """

    def __init__(self, project_root: str, start_options: Sequence[str], serena_config: SerenaConfig, build: InstalledBuild) -> None:
        """
        :param project_root: the resolved path of the project
        :param start_options: the command-line arguments that configure the server, apart from the project
        :param serena_config: the global configuration
        :param build: the installation of Serena
        """
        self._project_root = project_root
        self._start_options = start_options
        self._serena_config = serena_config
        self._build = build

    def get_digest(self) -> str:
        """
        :return: a short hash value, which is suitable as a file name
        """
        parts = json.dumps([list(part) for part in self._iter_parts()], default=str)
        return hashlib.sha256(parts.encode()).hexdigest()[:16]

    def _iter_parts(self) -> Iterator[tuple[str, Any]]:
        """
        :return: an iterator over labels and values, where the values are all that may have an influence on the server
        """
        yield "project root", self._project_root
        yield "build", self._build.get_id()
        yield "start options", list(self._start_options)

        # global configuration, without the list of projects, which changes whenever a project is opened for the first time
        config_file = self._serena_config.config_file_path
        if config_file is not None:
            yield "serena config", {name: value for name, value in load_yaml(config_file).items() if name != "projects"}

        # project configuration
        project_file = Path(self._serena_config.get_project_yml_location(self._project_root))
        yield from self._iter_files([project_file, project_file.with_name(ProjectConfig.SERENA_LOCAL_PROJECT_FILE)])

        # contexts, modes and prompts
        paths = SerenaPaths()
        for directory in (paths.user_contexts_dir, paths.user_modes_dir, paths.user_prompt_templates_dir):
            yield from self._iter_files(sorted(path for path in Path(directory).rglob("*") if path.is_file()))
        names_or_paths = [*self._start_options, *self._iter_configured_modes()]
        yield from self._iter_files([Path(value) for value in names_or_paths if looks_like_yaml_path(value)])

    def _iter_configured_modes(self) -> Iterator[str]:
        """
        :return: an iterator over the names and paths of the modes that are selected in the global and project configuration
        """
        yield from self._serena_config.base_modes or ()
        yield from self._serena_config.default_modes or ()
        registered_project = self._serena_config.get_registered_project(self._project_root)
        if registered_project is not None:
            yield from registered_project.project_config.default_modes or ()
            yield from registered_project.project_config.added_modes or ()

    @staticmethod
    def _iter_files(paths: Sequence[Path]) -> Iterator[tuple[str, str | None]]:
        for path in paths:
            yield str(path), hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


class SharedModeLauncher:
    """
    Runs the current session with a server that it shares with other sessions.
    """

    _MAX_SOCKET_PATH_LENGTH = 103
    """
    the maximum length in bytes on macOS; other platforms allow a little more
    """

    def __init__(self, project: str | None, context: str, start_options: Sequence[str]) -> None:
        """
        :param project: the path or name of the session's project, or None if there is none
        :param context: the name of the context or the path of its YAML file
        :param start_options: the explicitly given command-line arguments for the server, except for the ones concerning
            the project and the transport; paths must be absolute
        """
        self._project = project
        self._context = context
        self._start_options = start_options

    def get_obstacle(self) -> str | None:
        """
        Determines whether the session can use a shared server, and makes the necessary preparations.

        :return: the reason why this is not possible, or None if it is
        """
        if sys.platform == "win32":
            return "this is not supported on Windows"
        if self._project is None:
            return "there is no project"
        try:
            if not SerenaAgentContext.load(self._context).single_project:
                return f"the context '{self._context}' allows switching to another project"
            if self._project_root is None:
                return f"the project '{self._project}' is unknown"
            if len(os.fsencode(self._socket_path)) > self._MAX_SOCKET_PATH_LENGTH:
                return f"the path of the socket is too long for the operating system ({self._socket_path})"
            self._prepare_sockets_dir()
        except Exception as e:
            return f"an error occurred ({e})"
        return None

    @staticmethod
    def _prepare_sockets_dir() -> None:
        # restrict access to the sockets, which is access to the servers, to the user
        sockets_dir = SerenaPaths().shared_instances_dir
        os.makedirs(sockets_dir, mode=0o700, exist_ok=True)
        os.chmod(sockets_dir, 0o700)

    def launch(self) -> NoReturn:
        """
        Replaces this process with one that connects the client to the shared server.
        This requires that :meth:`get_obstacle` has not returned an obstacle.
        """
        assert self._project_root is not None
        unshared_command = python_command(
            "-c",
            "from serena.cli import top_level; top_level()",
            "start-mcp-server",
            *self._start_options,
            "--project",
            self._project_root,
        )
        arguments = RelayArguments(
            socket_path=self._socket_path,
            server_command=[*unshared_command, "--shared-socket", self._socket_path],
            fallback_command=unshared_command,
        )
        log.info("Connecting to the shared server on %s", self._socket_path)
        os.execv(sys.executable, arguments.to_command())

    @cached_property
    def _serena_config(self) -> SerenaConfig:
        return SerenaConfig.from_config_file()

    @cached_property
    def _project_root(self) -> str | None:
        """
        The resolved path of the project, or None if the project is unknown
        """
        assert self._project is not None

        # This completes the configuration files and saves them, which the server would otherwise do when it starts.
        # They would then change after the key has been computed, and the next session would get a different one.
        registered_project = self._serena_config.get_registered_project(self._project, autoregister=True)

        if os.path.isdir(self._project):
            return os.path.realpath(self._project)
        return os.path.realpath(registered_project.project_root) if registered_project is not None else None

    @cached_property
    def _socket_path(self) -> str:
        assert self._project_root is not None
        key = SharedInstanceKey(self._project_root, self._start_options, self._serena_config, InstalledBuild.current())
        return os.path.join(SerenaPaths().shared_instances_dir, f"{key.get_digest()}.sock")
