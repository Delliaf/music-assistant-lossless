"""Check Home Assistant's image assets separately from the provider's SVG package."""

from PIL import Image

from tests import REPOSITORY


def test_addon_has_transparent_png_icon_and_logo() -> None:
    """The app-store assets use real PNG files with a visible, unclipped mark."""
    for name, size in (("icon.png", 128), ("logo.png", 256)):
        with Image.open(REPOSITORY / "music_assistant_lossless" / name) as image:
            assert image.format == "PNG"
            assert image.mode == "RGBA"
            assert image.size == (size, size)
            assert image.getchannel("A").getextrema() == (0, 255)
            assert image.getchannel("A").getpixel((0, 0)) == 0
