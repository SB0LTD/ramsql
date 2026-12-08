"""Build src/windows/ramsql.ico from the website's shield emblem.

The shield sits on a black square; everything outside its white outline is
made transparent (flood fill from the corners), so the icon keeps the
shield shape on any Explorer or taskbar background. Run after changing
ramsql.com/public/android-chrome-512x512.png:

    python tools/make_windows_icon.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "ramsql.com" / "public" / "android-chrome-512x512.png"
TARGET = ROOT / "src" / "windows" / "ramsql.ico"
SIZES = [256, 128, 64, 48, 40, 32, 24, 20, 16]


def shield() -> Image.Image:
    image = Image.open(SOURCE).convert("RGBA")
    # Mark the outside: flood the black background from every corner.
    marker = (255, 0, 255, 255)
    width, height = image.size
    for corner in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
        ImageDraw.floodfill(image, corner, marker, thresh=60)
    pixels = image.load()
    for y in range(height):
        for x in range(width):
            if pixels[x, y] == marker:
                pixels[x, y] = (0, 0, 0, 0)
    return image.crop(image.getbbox())


def square(image: Image.Image) -> Image.Image:
    side = max(image.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
    return canvas


def main() -> None:
    art = square(shield())
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    art.resize((256, 256), Image.LANCZOS).save(TARGET, sizes=[(s, s) for s in SIZES])
    print(f"wrote {TARGET.relative_to(ROOT)} ({TARGET.stat().st_size} bytes, sizes {SIZES})")


if __name__ == "__main__":
    main()
