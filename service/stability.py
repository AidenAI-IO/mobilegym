"""Screen samples for motion detection, independent of observation screenshots."""

import io
import struct

from PIL import Image


def stability_grid(png: bytes) -> bytes:
    """Return row-major little-endian (luma sum, sample count) pairs."""
    with Image.open(io.BytesIO(png)) as image:
        width, height = image.size
        pixels = image.convert("L").tobytes()

    # Match the Agent's ordinary stability sampler on a CSS-pixel frame.
    # Exclude the status area and restart the two-pixel step in every block.
    top = height * 8 // 100
    columns, rows = 40, 80
    if width < columns or height - top < rows:
        raise ValueError("Frame too small for the stability grid")
    output = bytearray()
    for row in range(rows):
        y0 = top + (height - top) * row // rows
        y1 = top + (height - top) * (row + 1) // rows
        for column in range(columns):
            x0 = width * column // columns
            x1 = width * (column + 1) // columns
            total = count = 0
            for offset in range(y0 * width, y1 * width, 2 * width):
                samples = pixels[offset + x0:offset + x1:2]
                total += sum(samples)
                count += len(samples)
            output.extend(struct.pack("<II", total, count))
    return bytes(output)
