"""Flyers as pictures, for stories, printing and link previews. Drawn from public details only."""

from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.models import PublicEvent
from app.notifier import PAPERS
from app.passes import qr_png

FONTS = Path(__file__).parent / "fonts"
INK = "#0B0B0F"
SHAPES = {"story": (1080, 1920), "link": (1200, 630)}


def flyer_png(event: PublicEvent, paper: str, link: str, shape: str) -> bytes:
    details = (event.title, event.neighborhood, event.starts)
    return _story(*details, paper, link) if shape == "story" else _link(*details, paper)


@lru_cache(maxsize=64)
def _story(title: str, place: str, starts: str, paper: str, link: str) -> bytes:
    """Phone-screen size. The code is for printed copies."""
    image, draw = _sheet("story", paper)
    left, right = 80, 1000
    # Instagram covers about 250 pixels at the top and bottom, so nothing important goes there.
    top = _title(draw, title, (left, 260), right - left, 690, 400)
    draw.rectangle((left, top + 40, right, top + 54), fill=INK)
    bold = _font("SchibstedGrotesk-Bold", 50)
    draw.text((left, top + 92), _fit(place, bold, right - left), font=bold, fill=INK)
    draw.text((left, top + 164), starts, font=bold, fill=INK)
    draw.text((left, 1262), "Address", font=_font("SchibstedGrotesk-Bold", 40), fill=INK)
    _bars(draw, left, 1330, right - left, 84)
    code = Image.open(BytesIO(qr_png(link))).convert("RGB").resize((210, 210), Image.NEAREST)
    image.paste(code, (right - 210, 1450))
    draw.text((left, 1450), "RSVP and it's", font=_font("LeagueGothic", 96), fill=INK)
    draw.text((left, 1546), "sent to you.", font=_font("LeagueGothic", 96), fill=INK)
    return _png(image)


@lru_cache(maxsize=64)
def _link(title: str, place: str, starts: str, paper: str) -> bytes:
    """What shows up when the link is pasted into a chat."""
    image, draw = _sheet("link", paper)
    left, right = 64, 1136
    top = _title(draw, title, (left, 44), right - left, 300, 260)
    draw.rectangle((left, top + 24, right, top + 34), fill=INK)
    bold = _font("SchibstedGrotesk-Bold", 40)
    draw.text((left, top + 52), _fit(f"{place}. {starts}", bold, right - left), font=bold, fill=INK)
    _bars(draw, left, 516, right - left, 60)
    return _png(image)


def _sheet(shape: str, paper: str) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    width, height = SHAPES[shape]
    image = Image.new("RGB", (width, height), PAPERS[paper])
    draw = ImageDraw.Draw(image)
    # The site's halftone: dots that grow toward the foot of the page.
    shade = tuple(round(channel * 0.8) for channel in image.getpixel((0, 0)))
    step = 18
    for y in range(height * 2 // 5, height + step, step):
        radius = 6 * (y - height * 2 / 5) / (height * 3 / 5)
        for x in range(step // 2, width + step, step):
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=shade)
    return image, draw


def _title(draw, title: str, corner: tuple[int, int], width: int, height: int, size: int) -> int:
    """Draw the title as large as it fits. Returns where it ends."""
    title = _drawable(title)
    while True:
        font = _font("LeagueGothic", size)
        lines = _wrap(title, font, width)
        leading = round(size * 0.88)
        fits = len(lines) * leading <= height and all(font.getlength(x) <= width for x in lines)
        if fits or size <= 40:
            break
        size -= 6
    x, y = corner
    for line in lines[: max(1, height // leading)]:
        # Anchored by its baseline, so the gap above the first line doesn't depend on its letters.
        draw.text((x, y + round(size * 0.74)), line, font=font, fill=INK, anchor="ls")
        y += leading
    return y + round(size * 0.06)


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines = [""]
    for word in text.split():
        longer = f"{lines[-1]} {word}".strip()
        if font.getlength(longer) <= width or not lines[-1]:
            lines[-1] = longer
        else:
            lines.append(word)
    return lines


def _fit(text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    text = _drawable(text)
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _drawable(text: str) -> str:
    """Leave out emoji and letters the font doesn't have, which would come out as boxes."""
    font = _font("LeagueGothic", 40)
    blank = bytes(font.getmask("\uffff"))
    kept = "".join(c for c in text if c.isspace() or bytes(font.getmask(c)) != blank)
    return " ".join(kept.split()) or "You're invited"


def _bars(draw, x: int, y: int, width: int, height: int) -> None:
    """The hidden address. Always the same three bars, so they give nothing away."""
    for share in (0.18, 0.46, 0.24):
        draw.rectangle((x, y, x + round(width * share), y + height), fill=INK)
        x += round(width * (share + 0.02))


@lru_cache(maxsize=256)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONTS / f"{name}.ttf", size)


def _png(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()
