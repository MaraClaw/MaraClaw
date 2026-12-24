"""What an upload becomes: a small upright square without metadata for an avatar, the whole square picture for a
company logo, or a refusal the sender can read."""

import os
from collections.abc import Callable
from io import BytesIO

import pytest
from PIL import Image

from app.services.avatars import AVATAR_PIXELS, AvatarImageError, render_avatar, render_logo

_ORIENTATION = 0x0112
_GPS = 0x8825
RED, BLUE = (220, 20, 20), (20, 20, 220)


def encoded(image: Image.Image, image_format: str, **options: object) -> bytes:
    output = BytesIO()
    image.save(output, image_format, **options)
    return output.getvalue()


def halves(size: tuple[int, int]) -> Image.Image:
    """Red on the left half, blue on the right."""
    image = Image.new("RGB", size, BLUE)
    image.paste(RED, (0, 0, size[0] // 2, size[1]))
    return image


def rendered(data: bytes) -> Image.Image:
    image = Image.open(BytesIO(render_avatar(data)))
    assert (image.format, image.size) == ("WEBP", (AVATAR_PIXELS, AVATAR_PIXELS))
    return image


def close_to(pixel: object, color: tuple[int, int, int]) -> bool:
    assert isinstance(pixel, tuple)
    return all(abs(channel - wanted) < 40 for channel, wanted in zip(pixel[:3], color, strict=True))


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
def test_the_middle_square_of_a_wide_image_is_kept(image_format: str) -> None:
    image = Image.new("RGB", (600, 200), BLUE)
    image.paste(RED, (200, 0, 400, 200))

    result = rendered(encoded(image, image_format))

    assert all(close_to(result.getpixel((x, 128)), RED) for x in (8, 128, 248))


def test_a_rotated_photo_is_stored_upright_without_its_metadata() -> None:
    # Given a camera photo that is stored sideways and carries where it was taken.
    exif = Image.Exif()
    exif[_ORIENTATION] = 6
    exif[_GPS] = {1: "N", 2: (10.0, 46.0, 0.0)}
    data = encoded(halves((400, 400)), "JPEG", exif=exif, quality=95, icc_profile=b"profile")

    result = rendered(data)

    # Then the left half is on top, and nothing but pixels is left.
    assert close_to(result.getpixel((128, 20)), RED)
    assert close_to(result.getpixel((128, 236)), BLUE)
    assert not result.getexif()
    assert "icc_profile" not in result.info


def test_transparency_survives() -> None:
    result = rendered(encoded(Image.new("RGBA", (64, 64), (0, 0, 0, 0)), "PNG"))
    assert result.getchannel("A").getextrema() == (0, 0)


def test_an_animation_becomes_its_first_frame() -> None:
    frames = [Image.new("RGB", (64, 64), color) for color in (RED, BLUE)]
    result = rendered(encoded(frames[0], "WEBP", save_all=True, append_images=frames[1:], duration=100))
    assert not getattr(result, "is_animated", False)
    assert close_to(result.getpixel((128, 128)), RED)


def test_the_least_compressible_image_fits_the_stored_size() -> None:
    noise = Image.frombytes("RGBA", (512, 512), os.urandom(512 * 512 * 4))
    # The check on ``avatar_images.image``.
    assert len(render_avatar(encoded(noise, "WEBP", quality=60))) <= 256 * 1024


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not an image",
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        encoded(halves((400, 400)), "JPEG")[:900],
        encoded(halves((400, 400)), "PNG")[:300],
        encoded(halves((40, 40)), "GIF"),
        encoded(halves((40, 40)), "TIFF"),
    ],
    ids=["empty", "text", "svg", "cut-jpeg", "cut-png", "gif", "tiff"],
)
def test_a_file_that_is_no_readable_png_jpeg_or_webp_is_refused(data: bytes) -> None:
    with pytest.raises(AvatarImageError, match="PNG, JPEG or WebP"):
        _ = render_avatar(data)


@pytest.mark.parametrize("render", [render_avatar, render_logo])
@pytest.mark.parametrize("size", [(2049, 10), (10, 2049), (20000, 20000)])
def test_too_many_pixels_are_refused_before_they_are_decoded(
    render: Callable[[bytes], bytes], size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = encoded(Image.new("1", size), "PNG")

    def decoded(*_: object) -> None:
        raise AssertionError("the pixels were decoded")

    monkeypatch.setattr("PIL.ImageFile.ImageFile.load", decoded)
    with pytest.raises(AvatarImageError, match="2048"):
        _ = render(data)


def test_a_logo_keeps_the_whole_picture_as_png() -> None:
    result = Image.open(BytesIO(render_logo(encoded(halves((400, 400)), "JPEG"))))

    assert (result.format, result.size) == ("PNG", (400, 400))
    assert close_to(result.getpixel((0, 200)), RED)
    assert close_to(result.getpixel((399, 200)), BLUE)


def test_a_rotated_logo_is_stored_upright_without_its_metadata() -> None:
    # Given a picture that is stored sideways and carries where it was taken.
    exif = Image.Exif()
    exif[_ORIENTATION] = 6
    exif[_GPS] = {1: "N", 2: (10.0, 46.0, 0.0)}
    data = encoded(halves((400, 400)), "JPEG", exif=exif, quality=95)

    result = Image.open(BytesIO(render_logo(data)))

    # Then the left half is on top, and the tags are gone.
    assert close_to(result.getpixel((300, 0)), RED)
    assert close_to(result.getpixel((100, 399)), BLUE)
    assert not result.getexif()


def test_a_logo_that_is_not_square_is_refused() -> None:
    with pytest.raises(AvatarImageError, match="1:1 square"):
        _ = render_logo(encoded(halves((400, 200)), "PNG"))
