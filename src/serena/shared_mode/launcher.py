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

from serena.agent import ActiveModes, ToolSet
from serena.config.context_mode import SerenaAgentContext, looks_like_yaml_path
from serena.config.serena_config import AgentInterface, ModeSelectionDefinition, ProjectConfig, RegisteredProject, SerenaConfig
from serena.config.serena_paths import SerenaPaths
from serena.repl.api.ext_api import ExternalProjectsApi
from serena.repl.facade import ApiScope
from serena.shared_mode.relay import RelayArguments
from serena.tools import QueryProjectTool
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
        return f"version {self.version}, files {self._get_files_digest()}"

    def _get_files_digest(self) -> str:
        """
        :return: a hash value of the names and contents of the packages' files
        """
        digest = hashlib.sha256()
        for package_dir in self.package_dirs:
            for path in sorted(package_dir.rglob("*")):
                if "__pycache__" not in path.parts and path.is_file():
                    for part in (path.relative_to(package_dir).as_posix().encode(), path.read_bytes()):
                        digest.update(hashlib.sha256(part).digest())
        return digest.hexdigest()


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
            yield from self._iter_files(sorted(path for path in Path(directory).rglob("*") if path.suffix in (".yml", ".yaml")))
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

    def __init__(
        self,
        project: str | None,
        context: str,
        mode_selection: ModeSelectionDefinition | None,
        agent_interface: AgentInterface | None,
        start_options: Sequence[str],
    ) -> None:
        """
        :param project: the path or name of the session's project, or None if there is none
        :param context: the name of the context or the path of its YAML file
        :param mode_selection: the modes selected for the session, or None if this is left to the configuration
        :param agent_interface: the agent interface selected for the session, or None if this is left to the configuration
        :param start_options: the explicitly given command-line arguments for the server, except for the ones concerning
            the project and the transport; paths must be absolute
        """
        self._project = project
        self._context = context
        self._mode_selection = mode_selection
        self._agent_interface = agent_interface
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
            context = SerenaAgentContext.load(self._context)
            if not context.single_project:
                return f"the context '{self._context}' allows switching to another project"
            if self._project_root is None:
                return f"the project '{self._project}' is unknown"
            if self._are_other_projects_accessible(context):
                return "other projects can be accessed"
            if len(os.fsencode(self._socket_path)) > self._MAX_SOCKET_PATH_LENGTH:
                return f"the path of the socket is too long for the operating system ({self._socket_path})"
            self._prepare_sockets_dir()
        except Exception as e:
            log.warning("The shared server cannot be used", exc_info=e)
            return f"an error occurred ({e})"
        return None

    def _are_other_projects_accessible(self, context: SerenaAgentContext) -> bool:
        """
        :param context: the session's context
        :return: whether the configuration includes the means of accessing other projects. The server's own check, which is based
            on what it actually exposes, is the decisive one; this one avoids starting a server that is bound to refuse.
        """
        project_config = None if self._registered_project is None else self._registered_project.project_config

        # determine the active modes
        modes = ActiveModes()
        for mode_selection in (self._serena_config, project_config, self._mode_selection):
            if mode_selection is not None:
                modes.apply(mode_selection)

        # apply all inclusions and exclusions
        definitions = [self._serena_config, context, *modes.get_modes(), *([] if project_config is None else [project_config])]
        if self._serena_config.determine_agent_interface(project_config).is_repl():
            api_scope = ApiScope()
            for definition in definitions:
                api_scope.process(definition)
            return api_scope.is_optional_facade_included(ExternalProjectsApi.NAME)
        return ToolSet.default().apply(*definitions).includes_name(QueryProjectTool.get_name_from_cls())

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
        # (using -m, because python-dotenv loads the project's .env file in processes that were started with -c)
        unshared_command = python_command("-m", "serena", "start-mcp-server", *self._start_options, "--project", self._project_root)
        arguments = RelayArguments(
            socket_path=self._socket_path,
            server_command=[*unshared_command, "--shared-socket", self._socket_path],
            server_dir=self._project_root,
            fallback_command=unshared_command,
        )
        log.info("Connecting to the shared server on %s", self._socket_path)
        os.execv(sys.executable, arguments.to_command())

    @cached_property
    def _serena_config(self) -> SerenaConfig:
        config = SerenaConfig.from_config_file()
        if self._agent_interface is not None:
            config.agent_interface = self._agent_interface
        return config

    @cached_property
    def _registered_project(self) -> RegisteredProject | None:
        """
        The project's registration, or None if it is unknown or has no configuration file yet
        """
        assert self._project is not None

        # This completes the configuration files and saves them, which the server would otherwise do when it starts.
        # They would then change after the key has been computed, and the next session would get a different one.
        return self._serena_config.get_registered_project(self._project, autoregister=True)

    @cached_property
    def _project_root(self) -> str | None:
        """
        The resolved path of the project, or None if the project is unknown
        """
        assert self._project is not None
        if self._registered_project is not None:
            # the same for all spellings of the path, which can differ in case on some file systems
            return os.path.realpath(self._registered_project.project_root)
        return os.path.realpath(self._project) if os.path.isdir(self._project) else None

    @cached_property
    def _socket_path(self) -> str:
        assert self._project_root is not None
        key = SharedInstanceKey(self._project_root, self._start_options, self._serena_config, InstalledBuild.current())
        return os.path.join(SerenaPaths().shared_instances_dir, f"{key.get_digest()}.sock")
