"""Shared fixtures for tests of Serena."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.dashboard.dashboard_api import SerenaDashboardAPI
from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClient, ServerNotFoundError
from serena.language_backend import BuiltinLanguageBackend
from serena.project import Project


@pytest.fixture(autouse=True)
def disable_dashboard_background_network() -> Iterator[None]:
    """
    SerenaDashboardAPI queries GitHub (news) and PyPI (newer version check) from background threads
    on construction. Tests must not depend on network access, so disable both; a test that needs
    either result should set the corresponding attribute on the instance directly.

    Uses a private MonkeyPatch rather than the ``monkeypatch`` fixture: requesting the shared fixture
    from an autouse fixture would set it up before ``setup_method``, so a test's own patches would
    still be active during ``teardown_method``.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
        mp.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)
        yield


@pytest.fixture(scope="module")
def _headless_agent() -> Iterator[SerenaAgent]:
    config = SerenaConfig(language_backend=BuiltinLanguageBackend.JETBRAINS.get_instance()).with_headless_mode_overrides()
    agent = SerenaAgent(serena_config=config)
    try:
        yield agent
    finally:
        agent.on_shutdown()


@pytest.fixture
def file_editing_agent(tmp_path: Path, _headless_agent: SerenaAgent) -> Iterator[SerenaAgent]:
    """A real editor and fresh project with IDE discovery disabled."""
    project = Project(
        project_root=str(tmp_path.resolve()),
        project_config=ProjectConfig(project_name="editing", language_servers=[]),
        serena_config=_headless_agent.serena_config,
    )
    with (
        patch.object(JetBrainsPluginClient, "from_project", side_effect=ServerNotFoundError),
        _headless_agent.active_project_context(project),
    ):
        yield _headless_agent
