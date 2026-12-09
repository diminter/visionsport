"""Typography-led template for Vision Sport corporate campaigns."""

import io

from PIL import Image, ImageDraw, ImageFont

from brand.launch_banner import BLUE, NAVY, SIZE, WHITE, YELLOW


def render_corporate_banner() -> bytes:
    image = Image.new("RGB", SIZE, NAVY)
    draw = ImageDraw.Draw(image)
    draw.polygon(((0, 670), (1080, 510), (1080, 970), (0, 1130)), fill=BLUE)
    for x in range(-400, 1080, 84):
        draw.line((x, 1100, x + 510, 610), fill=NAVY, width=3)
    draw.rectangle((82, 105, 998, 112), fill=YELLOW)
    for text, y, size, color in (
        ("VISION SPORT", 200, 101, WHITE),
        ("GLOBAL LIVE SPORTS", 365, 66, WHITE),
        ("DATA & COVERAGE", 460, 73, YELLOW),
        ("Every Game. Every Second. Every Detail.", 1218, 41, WHITE),
    ):
        draw.text((540, y), text, font=ImageFont.load_default(size=size), fill=color, anchor="mm")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
