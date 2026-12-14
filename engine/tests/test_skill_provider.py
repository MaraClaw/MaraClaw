import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from tests.skill_http_fakes import GitHubTree, WireReply, WireRequest, WireServer, skill_pools

from app.api import skills
from app.core.json_types import JsonValue
from app.services import skill_provider, skill_transport
from app.services.skill_provider import parse_skill_md_frontmatter
from app.services.skill_transport import SkillDownloadBudget, SkillDownloadRefused

SKILL = "---\nname: reporting\ndescription: Generate reports\n---\n# Reporting\n"
IMPORT_URL = "https://github.com/acme/skills/tree/main/skills/reporting"


def _json(payload: JsonValue, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _queued(responses: list[httpx.Response], urls: list[str] | None = None) -> httpx.MockTransport:
    """Answers the queued responses in order, then never answers again."""

    async def handle(request: httpx.Request) -> httpx.Response:
        if urls is not None:
            urls.append(str(request.url))
        if not responses:
            await asyncio.Event().wait()
        return responses.pop(0)

    return httpx.MockTransport(handle)


def _many_files(count: int) -> dict[str, str]:
    """``count`` files in depth-first listing order: SKILL.md, then two folders of small files."""
    files = {"SKILL.md": SKILL}
    for index in range(count - 1):
        folder = "scripts" if index % 2 else "references"
        files[f"{folder}/part-{index:02d}.md"] = f"part {index}\n" + "x" * 200
    return dict(sorted(files.items(), key=lambda item: (item[0] != "SKILL.md", "/" in item[0], item[0])))


def _user() -> Any:
    return SimpleNamespace(id=None, tenant_id=None, role="org_admin")


async def _preview(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(skills, "_get_github_token", AsyncMock(return_value="gh-token"))
    async with asyncio.timeout(30):
        return await skills.preview_url_import(skills.UrlImportIn(url=IMPORT_URL), _user())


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


async def test_fetch_clawhub_json_parses_valid_fields_and_ignores_malformed_fields() -> None:
    responses = [
        _json(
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

    async with skill_pools(_queued(responses)):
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


async def test_fetch_clawhub_json_rejects_non_mapping_root() -> None:
    responses = [_json([]), _json([]), _json([])]

    async with skill_pools(_queued(responses)):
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


async def test_fetch_github_directory_preserves_valid_file_payload() -> None:
    encoded = base64.b64encode(b"# Research").decode()
    responses = [
        _json(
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
        _json({"content": encoded}),
    ]

    async with skill_pools(_queued(responses)):
        files = await skills._fetch_github_directory("acme", "skills", "", token="token", budget=SkillDownloadBudget())

    assert files == [{"path": "SKILL.md", "content": "# Research"}]


async def test_fetch_github_directory_rejects_malformed_file_payload() -> None:
    responses = [
        _json(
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

    async with skill_pools(_queued(responses)):
        with pytest.raises(HTTPException) as raised:
            await skills._fetch_github_directory("acme", "skills", "", token="token", budget=SkillDownloadBudget())

    assert raised.value.status_code == 502


async def test_fetch_clawhub_json_keeps_only_the_first_results_up_to_the_cap() -> None:
    total = skill_provider.MAX_CLAWHUB_RESULTS + 15
    responses = [_json({"results": [{"slug": f"skill-{index}"} for index in range(total)]})]

    async with skill_pools(_queued(responses)):
        payload, _ = await skills._fetch_clawhub_json(
            lambda base: f"{base}/search", preferred_base="https://clawhub.test"
        )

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
    responses = [_json({}, 404)][:answered_first]
    urls: list[str] = []
    deadlines: list[float] = []
    real_timeout = asyncio.timeout

    def recording_timeout(delay: float | None):
        deadlines.append(delay or 0.0)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", recording_timeout)

    async with skill_pools(_queued(responses, urls)):
        with pytest.raises(HTTPException) as raised:
            await skills._fetch_clawhub_json(lambda base: f"{base}/search")

    assert raised.value.status_code == 504
    assert urls == ["https://primary.test/api/search", "https://mirror.test/api/search"][: answered_first + 1]
    assert deadlines == [0.0]


@pytest.mark.parametrize("earlier", ["budget", "clawhub"])
async def test_clawhub_metadata_stops_at_whichever_of_the_budget_and_the_clawhub_deadline_is_earlier(
    monkeypatch: pytest.MonkeyPatch, earlier: str
) -> None:
    # Given a primary that never answers, under an operation budget and the ClawHub deadline, one of them zero.
    monkeypatch.setattr(skill_provider, "CLAWHUB_BASE", "https://primary.test/api")
    monkeypatch.setattr(skill_provider, "CLAWHUB_MIRROR_BASE", "https://mirror.test/api")
    if earlier == "budget":
        monkeypatch.setattr(skill_transport, "DOWNLOAD_SECONDS", 0.0)
    else:
        monkeypatch.setattr(skill_provider, "CLAWHUB_DEADLINE_SECONDS", 0.0)
    urls: list[str] = []

    # When the metadata is fetched.
    async with skill_pools(_queued([], urls)):
        with pytest.raises(HTTPException) as raised:
            await skills._fetch_clawhub_skill_meta("research", budget=SkillDownloadBudget())

    # Then the earlier one ends it with the timeout status, and a spent budget is not retried on the mirror.
    assert raised.value.status_code == 504
    assert isinstance(raised.value, SkillDownloadRefused) is (earlier == "budget")
    assert urls == ["https://primary.test/api/v1/skills/research"]


async def test_clawhub_metadata_sends_the_key_to_the_primary_and_never_to_a_mirror_on_another_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a primary that fails and a mirror on an unrelated host that answers.
    monkeypatch.setattr(skill_provider, "CLAWHUB_BASE", "https://primary.test/api")
    monkeypatch.setattr(skill_provider, "CLAWHUB_MIRROR_BASE", "https://mirror.example.net/api")
    seen: list[tuple[str, str | None]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "primary.test":
            return _json({}, 503)
        return _json({"skill": {"displayName": "Research"}})

    # When the metadata is fetched with the tenant's key.
    async with skill_pools(httpx.MockTransport(handle)):
        payload, base_url = await skills._fetch_clawhub_skill_meta(
            "research", api_key="tenant-key", budget=SkillDownloadBudget()
        )

    # Then the mirror answers without having seen the key, and the primary got it.
    assert (payload.get("skill"), base_url) == ({"displayName": "Research"}, "https://mirror.example.net/api")
    assert seen == [("primary.test", "Bearer tenant-key"), ("mirror.example.net", None)]


async def test_github_import_of_many_files_reuses_one_pooled_connection_in_listing_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a 40-file skill whose listings carry no sizes, and one listing entry that points at another host.
    files = _many_files(40)
    tree = GitHubTree("", files, foreign="references/part-00.md")
    async with WireServer(tree.respond) as github, WireServer(tree.respond) as foreign, skill_pools():
        tree.origin, tree.foreign_origin = github.origin, foreign.origin
        monkeypatch.setattr(skill_provider, "GITHUB_API", github.origin)

        # When the import is previewed.
        preview = await _preview(monkeypatch)

    # Then every file arrives in depth-first listing order over one pooled connection per host.
    assert [file["path"] for file in preview["files"]] == list(files)
    assert (github.connections, foreign.connections) == (1, 1)
    assert len(github.requests) == 3 + len(files) - 1
    # And the token goes only to the GitHub API origin.
    assert {request.headers.get("authorization") for request in github.requests} == {"Bearer gh-token"}
    assert [request.headers.get("authorization") for request in foreign.requests] == [None]


async def test_github_import_applies_the_package_size_limit_to_decoded_content_when_listings_omit_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given listings without sizes whose files decode to more than the package limit.
    half = "y" * (skill_provider.MAX_SKILL_SIZE // 2 + 1)
    tree = GitHubTree("", {"SKILL.md": SKILL, "a.md": half, "b.md": half, "c.md": "never fetched"})
    async with WireServer(tree.respond) as github, skill_pools():
        tree.origin = github.origin
        monkeypatch.setattr(skill_provider, "GITHUB_API", github.origin)

        # When the import is previewed.
        with pytest.raises(HTTPException) as raised:
            await _preview(monkeypatch)

    # Then the package size limit refuses it at the file that crossed it.
    assert raised.value.status_code == 413
    assert not isinstance(raised.value, SkillDownloadRefused)
    assert not any(request.path.endswith("/c.md") for request in github.requests)


@pytest.mark.parametrize(("limit", "value"), [("MAX_DOWNLOAD_REQUESTS", 10), ("MAX_DOWNLOAD_BYTES", 8_000)])
async def test_github_import_stops_at_the_operation_budget_before_persisting_anything(
    monkeypatch: pytest.MonkeyPatch, limit: str, value: int
) -> None:
    # Given a 40-file skill without listing sizes and an operation budget it does not fit.
    monkeypatch.setattr(skill_transport, limit, value)
    files = _many_files(40)
    tree = GitHubTree("", files)
    save = AsyncMock(return_value={"id": "skill-id", "name": "reporting", "folder_name": "reporting"})
    monkeypatch.setattr(skills, "_save_skill_to_db", save)
    monkeypatch.setattr(skills, "_fresh_import_actor", AsyncMock())
    monkeypatch.setattr(skills, "connection_ctx", nullcontext)
    monkeypatch.setattr(skills, "_get_github_token", AsyncMock(return_value="gh-token"))
    async with WireServer(tree.respond) as github, skill_pools():
        tree.origin = github.origin
        monkeypatch.setattr(skill_provider, "GITHUB_API", github.origin)

        # When the import runs.
        with pytest.raises(HTTPException) as raised:
            async with asyncio.timeout(30):
                await skills.import_from_url(skills.UrlImportIn(url=IMPORT_URL), _user())

    # Then the budget refuses it with the size-limit status, traversal stopped there and nothing was saved.
    assert isinstance(raised.value, SkillDownloadRefused)
    assert raised.value.status_code == 413
    assert raised.value.reason == ("requests" if limit == "MAX_DOWNLOAD_REQUESTS" else "bytes")
    if limit == "MAX_DOWNLOAD_REQUESTS":
        assert len(github.requests) == value
    assert len(github.requests) < 3 + len(files) - 1
    save.assert_not_awaited()


async def test_github_import_stops_at_the_operation_time_budget_on_a_stalled_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a skill whose third file never finishes, under a deadline that expires at the first real wait.
    monkeypatch.setattr(skill_transport, "DOWNLOAD_SECONDS", 0.0)
    monkeypatch.setattr(skill_provider, "GITHUB_API", "https://github-api.test")
    files = _many_files(6)
    tree = GitHubTree("https://github-api.test", files)
    stalled = list(files)[2]
    paths: list[str] = []

    class Stall(httpx.AsyncByteStream):
        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"content": "'
            await asyncio.Event().wait()

    async def handle(request: httpx.Request) -> httpx.Response:
        wire = WireRequest(0, request.url.raw_path.decode(), dict(request.headers))
        paths.append(wire.path)
        if wire.path.endswith(stalled):
            return httpx.Response(200, stream=Stall(), headers={"content-type": "application/json"})
        reply: WireReply = tree.respond(wire)
        return httpx.Response(reply.status, content=reply.body, headers=reply.headers)

    async with skill_pools(httpx.MockTransport(handle)):
        # When the import is previewed.
        with pytest.raises(HTTPException) as raised:
            await _preview(monkeypatch)

    # Then the operation deadline ends the stalled transfer with the timeout status, and nothing after it is fetched.
    assert isinstance(raised.value, SkillDownloadRefused)
    assert (raised.value.status_code, raised.value.reason) == (504, "time")
    assert paths[-1].endswith(stalled)


async def test_shutdown_closes_the_pooled_connections_and_the_next_operation_opens_fresh_ones() -> None:
    # Given a pooled GitHub connection.
    tree = GitHubTree("", {"SKILL.md": SKILL})
    async with WireServer(tree.respond) as github, skill_pools():
        tree.origin = github.origin
        url = f"{github.origin}/repos/acme/skills/contents/skills/reporting/SKILL.md?ref=main"
        first = await skill_transport.GITHUB.get(url, SkillDownloadBudget(), hop_timeout=5)
        again = await skill_transport.GITHUB.get(url, SkillDownloadBudget(), hop_timeout=5)
        assert github.connections == 1

        # When the app shuts the transport down, and a new operation runs afterwards.
        await skill_transport.shutdown_skill_transport()
        after = await skill_transport.GITHUB.get(url, SkillDownloadBudget(), hop_timeout=5)

    # Then the old connection was closed and a fresh one serves the next operation.
    assert first.status_code == again.status_code == after.status_code == 200
    assert github.connections == 2
