import os

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from app.config import Settings

_BOUNDS = {
    "SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS": (300, 30, 86400),
    "GROK_SUBSCRIPTION_RENEW_AHEAD_SECONDS": (3600, 300, 2592000),
    "CHATGPT_SUBSCRIPTION_RENEW_AHEAD_SECONDS": (86400, 300, 2592000),
    "SUBSCRIPTION_RENEWAL_BLOCK_SECONDS": (43200, 300, 2592000),
}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        monkeypatch.delenv(name)


def _settings_without_dotenv() -> Settings:
    # Use the typed base initializer; Pyright's synthesized Settings signature omits _env_file.
    settings = Settings.__new__(Settings)
    BaseSettings.__init__(settings, _env_file=None)
    return settings


def test_renewal_settings_default_to_the_documented_values_when_environment_is_empty() -> None:
    # Given an isolated environment and disabled dotenv loading.
    settings = _settings_without_dotenv()

    # Then each setting carries the documented default.
    for name, (default, _low, _high) in _BOUNDS.items():
        assert getattr(settings, name) == default


@pytest.mark.parametrize("name", _BOUNDS)
def test_renewal_settings_accept_their_inclusive_bounds(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _, low, high = _BOUNDS[name]
    for value in (low, high):
        # Given a value on a bound, when settings parse it, then it is carried unchanged.
        monkeypatch.setenv(name, str(value))
        assert getattr(_settings_without_dotenv(), name) == value


@pytest.mark.parametrize("name", _BOUNDS)
def test_renewal_settings_reject_values_outside_their_bounds(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _, low, high = _BOUNDS[name]
    for value in (low - 1, high + 1):
        # Given a value just outside a bound, when settings parse it, then validation fails before a loop runs.
        monkeypatch.setenv(name, str(value))
        with pytest.raises(ValidationError):
            _settings_without_dotenv()
