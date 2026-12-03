import asyncio
import base64
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.api import skills
from app.core.json_types import JsonValue
from app.services import skill_provider
from app.services.skill_provider import parse_skill_md_frontmatter


class FakeResponse:
    def __init__(self, payload: JsonValue) -> None:
        self._payload = payload
        self.status_code = 200
        self.headers = {"content-type": "application/json"}

    def json(self) -> JsonValue:
        return self._payload


class FakeAsyncClient:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = responses

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback) -> bool:
        return False

    async def get(self, _url: str, **_kwargs) -> FakeResponse:
        return self._responses.pop(0)


def _client_factory(responses: list[FakeResponse]):
    def build_client(*_args, **_kwargs):
        return FakeAsyncClient(responses)

    return build_client


class StallingAsyncClient(FakeAsyncClient):
    """Answers the queued responses, then never answers again."""

    def __init__(self, responses: list[FakeResponse], urls: list[str]) -> None:
        super().__init__(responses)
        self._urls = urls

    @override
    async def get(self, _url: str, **_kwargs) -> FakeResponse:
        self._urls.append(_url)
        if not self._responses:
            await asyncio.Event().wait()
        return await super().get(_url, **_kwargs)


async def test_install_from_clawhub_defaults_null_moderation_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_versions = []
    sources = []

    async def fetch_metadata(*_args, **_kwargs):
        return {
            "skill": {"displayName": "Research"},
            "owner": {"handle": "acme"},
            "moderation": None,
        }, "https://clawhub.test"

    async def fetch_archive(*_args, **kwargs):
        selected_versions.append(kwargs.get("version"))
        return [{"path": "SKILL.md", "content": "# Research"}], "https://clawhub.test"

    async def save_skill(*_args, **kwargs):
        sources.append(kwargs.get("source_metadata"))
        return {"id": "skill-id", "name": "Research", "folder_name": "research"}

    monkeypatch.setattr(skills, "_fetch_clawhub_skill_meta", fetch_metadata)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_archive", fetch_archive)
    monkeypatch.setattr(skills, "_save_skill_to_db", save_skill)
    monkeypatch.setattr(skills, "connection_ctx", nullcontext)

    user: Any = SimpleNamespace(display_name="Test User", tenant_id=None, id=None, role="member")
    monkeypatch.setattr(skills, "_fresh_import_actor", AsyncMock(return_value=user))
    result = await skills.install_from_clawhub(
        skills.ClawhubInstallIn(slug="research", version="1.2.3"),
        user,
    )

    assert result["is_suspicious"] is False
    assert result["moderation_summary"] == ""
    assert selected_versions == ["1.2.3"]
    assert sources[0].requested_version == "1.2.3"
    assert sources[0].owner == "acme"


async def test_fetch_clawhub_json_parses_valid_fields_and_ignores_malformed_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        FakeResponse(
            {
                "results": [
                    {
                        "slug": "research",
                        "displayName": "Research",
                        "summary": "A research skill",
                        "score": 0.9,
                        "version": "1.0.0",
                        "updatedAt": 1704110400000,
                    },
                    {"slug": "partial", "summary": ["invalid"], "score": True, "updatedAt": "invalid"},
                ],
                "skill": {"displayName": "Research", "summary": ["invalid"]},
                "owner": {"handle": "acme"},
                "moderation": None,
            }
        )
    ]
    monkeypatch.setattr(httpx, "AsyncClient", _client_factory(responses))

    payload, base_url = await skills._fetch_clawhub_json(
        lambda base: f"{base}/search", preferred_base="https://clawhub.test"
    )

    assert base_url == "https://clawhub.test"
    assert payload == {
        "results": [
            {
                "slug": "research",
                "displayName": "Research",
                "summary": "A research skill",
                "score": 0.9,
                "version": "1.0.0",
                "updatedAt": 1704110400000,
            },
            {"slug": "partial"},
        ],
        "skill": {"displayName": "Research"},
        "owner": {"handle": "acme"},
        "moderation": None,
    }


async def test_fetch_clawhub_json_rejects_non_mapping_root(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [FakeResponse([]), FakeResponse([]), FakeResponse([])]
    monkeypatch.setattr(httpx, "AsyncClient", _client_factory(responses))

    with pytest.raises(HTTPException) as raised:
        await skills._fetch_clawhub_json(lambda base: f"{base}/search", preferred_base="https://clawhub.test")

    assert raised.value.status_code == 502


def test_parse_skill_md_frontmatter_keeps_only_string_fields() -> None:
    frontmatter = skills._parse_skill_md_frontmatter(
        "---\nname: Research\ndescription: Collect findings\nextra: ignored\n---\n# Research"
    )

    assert frontmatter == {"name": "Research", "description": "Collect findings"}


def test_parse_skill_md_frontmatter_defaults_malformed_values() -> None:
    frontmatter = skills._parse_skill_md_frontmatter("---\nname:\n  - Research\ndescription: 3\n---\n# Research")

    assert frontmatter == {}


@pytest.mark.parametrize("folder", ["mcp-installer", "file-share-links"])
def test_bundled_template_skill_metadata_when_parsing_bundled_template(folder: str) -> None:
    # Given
    template = Path(__file__).resolve().parents[1] / "agent_template" / "skills" / folder / "SKILL.md"
    content = template.read_text(encoding="utf-8")

    # When
    frontmatter = parse_skill_md_frontmatter(content)

    # Then
    assert frontmatter.get("name") == folder
    assert frontmatter.get("description", "").strip()


async def test_fetch_github_directory_preserves_valid_file_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded = base64.b64encode(b"# Research").decode()
    responses = [
        FakeResponse(
            [
                {
                    "name": "SKILL.md",
                    "type": "file",
                    "path": "SKILL.md",
                    "url": "https://github.test/SKILL.md",
                    "size": 10,
                }
            ]
        ),
        FakeResponse({"content": encoded}),
    ]
    monkeypatch.setattr(httpx, "AsyncClient", _client_factory(responses))

    files = await skills._fetch_github_directory("acme", "skills", "", token="token")

    assert files == [{"path": "SKILL.md", "content": "# Research"}]


async def test_fetch_github_directory_rejects_malformed_file_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [
        FakeResponse(
            [
                {
                    "name": 3,
                    "type": "file",
                    "path": "SKILL.md",
                    "url": "https://github.test/SKILL.md",
                }
            ]
        )
    ]
    monkeypatch.setattr(httpx, "AsyncClient", _client_factory(responses))

    with pytest.raises(HTTPException) as raised:
        await skills._fetch_github_directory("acme", "skills", "", token="token")

    assert raised.value.status_code == 502


async def test_fetch_clawhub_json_keeps_only_the_first_results_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    total = skill_provider.MAX_CLAWHUB_RESULTS + 15
    responses = [FakeResponse({"results": [{"slug": f"skill-{index}"} for index in range(total)]})]
    monkeypatch.setattr(httpx, "AsyncClient", _client_factory(responses))

    payload, _ = await skills._fetch_clawhub_json(lambda base: f"{base}/search", preferred_base="https://clawhub.test")

    assert [result.get("slug") for result in payload.get("results", [])] == [
        f"skill-{index}" for index in range(skill_provider.MAX_CLAWHUB_RESULTS)
    ]


@pytest.mark.parametrize("answered_first", [0, 1])
async def test_fetch_clawhub_json_stops_at_one_deadline_shared_by_the_primary_and_the_mirror(
    monkeypatch: pytest.MonkeyPatch, answered_first: int
) -> None:
    # A deadline of zero expires at the first await that really suspends, so no clock is needed.
    monkeypatch.setattr(skill_provider, "CLAWHUB_BASE", "https://primary.test/api")
    monkeypatch.setattr(skill_provider, "CLAWHUB_MIRROR_BASE", "https://mirror.test/api")
    monkeypatch.setattr(skill_provider, "CLAWHUB_DEADLINE_SECONDS", 0.0)
    unavailable = FakeResponse({})
    unavailable.status_code = 404
    responses = [unavailable][:answered_first]
    urls: list[str] = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda *_args, **_kwargs: StallingAsyncClient(responses, urls))
    deadlines: list[float] = []
    real_timeout = asyncio.timeout

    def recording_timeout(delay: float | None):
        deadlines.append(delay or 0.0)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", recording_timeout)

    with pytest.raises(HTTPException) as raised:
        await skills._fetch_clawhub_json(lambda base: f"{base}/search")

    assert raised.value.status_code == 504
    assert urls == ["https://primary.test/api/search", "https://mirror.test/api/search"][: answered_first + 1]
    assert deadlines == [0.0]
