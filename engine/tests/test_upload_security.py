import pytest

from app.api import avatars, tenants, upload
from app.api.upload import validate_upload_filename
from app.services.avatars import MAX_UPLOAD_BYTES
from app.services.document_parser import MAX_INPUT_BYTES
from upload_body_fixtures import assert_multipart_ceiling_refuses


@pytest.mark.parametrize("filename", ["../secret.pdf", "nested/file.pdf", "nested\\file.pdf", ".", ".."])
def test_validate_upload_filename_rejects_path_components(filename: str):
    # Given: an upload name containing a path component
    # When: the route validates the upload boundary
    # Then: it rejects a name that could escape its storage location
    with pytest.raises(ValueError, match="filename"):
        validate_upload_filename(filename)


def test_validate_upload_filename_accepts_a_plain_filename():
    # Given: a normal client filename
    # When: the route validates the upload boundary
    filename = validate_upload_filename("report.pdf")

    # Then: the storage name is preserved
    assert filename == "report.pdf"


@pytest.mark.parametrize("declared_length", [True, False], ids=["declared", "chunked"])
async def test_chat_ceiling_refuses_before_parsing_or_authorizing(
    monkeypatch: pytest.MonkeyPatch, declared_length: bool
) -> None:
    await assert_multipart_ceiling_refuses(
        monkeypatch, "/api/chat/upload", MAX_INPUT_BYTES, upload, "validate_upload_filename", declared_length
    )


@pytest.mark.parametrize("declared_length", [True, False], ids=["declared", "chunked"])
async def test_logo_ceiling_refuses_before_parsing_or_authorizing(
    monkeypatch: pytest.MonkeyPatch, declared_length: bool
) -> None:
    await assert_multipart_ceiling_refuses(
        monkeypatch,
        "/api/tenants/00000000-0000-0000-0000-000000000001/logo",
        1024 * 1024,
        tenants,
        "_get_updateable_tenant",
        declared_length,
    )


@pytest.mark.parametrize("target", ["me", "users/{id}", "agents/{id}"])
@pytest.mark.parametrize("declared_length", [True, False], ids=["declared", "chunked"])
async def test_avatar_ceiling_refuses_before_parsing_or_authorizing(
    monkeypatch: pytest.MonkeyPatch, declared_length: bool, target: str
) -> None:
    await assert_multipart_ceiling_refuses(
        monkeypatch,
        "/api/avatars/" + target.format(id="00000000-0000-0000-0000-000000000001"),
        MAX_UPLOAD_BYTES,
        avatars,
        "_uploaded_image",
        declared_length,
        method="PUT",
    )
