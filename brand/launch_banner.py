"""Original Vision Sport launch artwork, rendered locally with Pillow."""

import io
import math

from PIL import Image, ImageDraw, ImageFont

NAVY = "#081525"
BLUE = "#007BFF"
YELLOW = "#FFC107"
WHITE = "#FFFFFF"
SIZE = (1080, 1350)


def render_banner() -> bytes:
    image = Image.new("RGB", SIZE, NAVY)
    draw = ImageDraw.Draw(image)
    draw.polygon([(0, 430), (1080, 215), (1080, 930), (0, 1145)], fill=BLUE)
    for x in range(35, 1080, 35):
        for y in range(30, 1240, 35):
            if 455 < y + x / 5 < 1125 and (x + y) % 70 == 30:
                draw.ellipse((x, y, x + 5, y + 5), fill=NAVY)
    draw.polygon([(0, 762), (153, 680), (39, 845), (415, 737), (0, 980)], fill=YELLOW)
    draw.polygon([(1080, 463), (970, 485), (1020, 398), (807, 486), (1080, 330)], fill=WHITE)
    draw.line((55, 1024, 1025, 830), fill=WHITE, width=8)
    draw.line((55, 1054, 1025, 860), fill=NAVY, width=10)
    _football(draw, 307, 747, 171)
    _basketball(draw, 752, 673, 174)

    draw.rectangle((66, 60, 1014, 119), outline=BLUE, width=3)
    _text(draw, (540, 90), "VISION SPORT", 32, WHITE)
    _text(draw, (540, 186), "A NEW VISION", 100, WHITE)
    _text(draw, (540, 296), "OF SPORTS.", 119, YELLOW)
    draw.rectangle((66, 1101, 1014, 1203), fill=YELLOW)
    _subtitle(draw)
    _text(draw, (540, 1260), "Every Game. Every Second. Every Detail.", 38, WHITE)

    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _text(draw, at, text, size, color):
    draw.text(at, text, font=ImageFont.load_default(size=size), fill=color, anchor="mm",
              stroke_width=1, stroke_fill=color)


def _subtitle(draw):
    # Draw the bullet marks explicitly because Pillow's bundled font lacks that glyph.
    words = ("Football", "Basketball", "Live Data")
    font = ImageFont.load_default(size=48)
    widths = [draw.textlength(word, font=font) for word in words]
    gap = 46
    x = (SIZE[0] - sum(widths) - gap * (len(words) - 1)) / 2
    for index, (word, width) in enumerate(zip(words, widths, strict=True)):
        draw.text((x, 1152), word, font=font, fill=NAVY, anchor="lm", stroke_width=1, stroke_fill=NAVY)
        x += width
        if index < len(words) - 1:
            center = x + gap / 2
            draw.ellipse((center - 4, 1148, center + 4, 1156), fill=NAVY)
            x += gap


def _football(draw, x, y, radius):
    draw.ellipse((x-radius+14, y-radius+14, x+radius+14, y+radius+14), fill=NAVY)
    draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=WHITE, outline=NAVY, width=10)
    angles = [math.radians(72 * i - 90) for i in range(5)]
    points = [(x + 57 * math.cos(a), y + 57 * math.sin(a)) for a in angles]
    draw.polygon(points, fill=NAVY)
    for point, a in zip(points, angles, strict=True):
        edge = (x + 147 * math.cos(a), y + 147 * math.sin(a))
        draw.line((*point, *edge), fill=NAVY, width=9)
        draw.ellipse((edge[0]-19, edge[1]-19, edge[0]+19, edge[1]+19), fill=NAVY)


def _basketball(draw, x, y, radius):
    draw.ellipse((x-radius+13, y-radius+15, x+radius+13, y+radius+15), fill=NAVY)
    draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=YELLOW, outline=NAVY, width=11)
    draw.line((x-radius+7, y, x+radius-7, y), fill=NAVY, width=10)
    draw.line((x, y-radius+7, x, y+radius-7), fill=NAVY, width=10)
    draw.arc((x-149, y-167, x-12, y+167), -90, 90, fill=NAVY, width=11)
    draw.arc((x+12, y-167, x+149, y+167), 90, 270, fill=NAVY, width=11)
