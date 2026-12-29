"""Convert Telegram stickers into images that Odoo can preview."""
import io
import logging

# Importing the plugin registers WebP, which Odoo leaves out when it preloads PIL.
from PIL import Image, WebPImagePlugin  # noqa: F401 pylint: disable=unused-import

_logger = logging.getLogger(__name__)

# Telegram stickers are 512 pixels wide; refuse images that would exhaust memory.
STICKER_MAX_PIXELS = 4096 * 4096


def sticker_to_png(content):
    """Return a static sticker or sticker thumbnail as PNG.

    Return None if it cannot be converted. The caller then keeps the original
    file, so a damaged upload never blocks the bot's update queue.
    """
    try:
        with Image.open(io.BytesIO(content), formats=("WEBP", "PNG", "JPEG")) as image:
            if image.width * image.height > STICKER_MAX_PIXELS:
                return None
            output = io.BytesIO()
            image.convert("RGBA").save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        _logger.warning("Telegram sticker conversion failed; keeping original.")
        return None
