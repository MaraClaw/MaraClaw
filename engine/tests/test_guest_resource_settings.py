import os

import pytest
from pydantic_settings import BaseSettings

from app.config import Settings


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        monkeypatch.delenv(name)


def _settings_without_dotenv() -> Settings:
    # Use the typed base initializer; Pyright's synthesized Settings signature omits _env_file.
    settings = Settings.__new__(Settings)
    BaseSettings.__init__(settings, _env_file=None)
    return settings


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("OPENCLAW_GUEST_MEMORY_LIMIT_BYTES", "0"),
        ("OPENCLAW_GUEST_MEMORY_LIMIT_BYTES", "-1"),
        ("OPENCLAW_GUEST_MEMORY_LIMIT_BYTES", "1073741824"),
        ("OPENCLAW_GUEST_CPUS", "0"),
        ("OPENCLAW_GUEST_CPUS", "-0.5"),
        ("OPENCLAW_GUEST_CPUS", "0.75"),
        ("OPENCLAW_GUEST_PIDS_LIMIT", "0"),
        ("OPENCLAW_GUEST_PIDS_LIMIT", "-1"),
        ("OPENCLAW_GUEST_PIDS_LIMIT", "256"),
    ],
)
def test_removed_guest_resource_setting_is_ignored_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: str
) -> None:
    # Given an operator's stale value for a per-guest limit that the organization tier now decides, one the old field
    # accepted or rejected.
    monkeypatch.setenv(setting, value)

    # When settings parse that environment without dotenv files.
    _settings_without_dotenv()

    # Then they build, and the setting is no longer a field.
    assert setting not in Settings.model_fields
