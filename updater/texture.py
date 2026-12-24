import hashlib
import io
import struct
import zlib

from PIL import Image, ImageChops


DELTA = "application/x-moenotes-rgba-delta-v1"
MAX_PIXELS = 32 << 20


def pixel_hash(image):
    # A PNG re-encoded by another runner may have different DEFLATE bytes.
    sha = hashlib.sha256(b"rgba8/1\0" + struct.pack(">II", *image.size))
    sha.update(image.tobytes())
    return sha.hexdigest()


def pack_delta(base_png, music_png):
    with Image.open(io.BytesIO(base_png), formats=["PNG"]) as base, \
            Image.open(io.BytesIO(music_png), formats=["PNG"]) as music:
        if base.size != music.size or base.width * base.height > MAX_PIXELS:
            raise ValueError("Incompatible jacket dimensions")
        rgba = music.convert("RGBA")
        delta = ImageChops.subtract_modulo(rgba, base.convert("RGBA"))
        packed = zlib.compress(delta.tobytes())
        if len(packed) >= len(music_png):
            return None
        return packed, dict(base=hashlib.sha256(base_png).hexdigest(), width=base.width,
                            height=base.height, rgba_sha256=pixel_hash(rgba))


def restore_delta(base_png, packed, ref):
    if hashlib.sha256(base_png).hexdigest() != ref["base"]:
        raise ValueError("Wrong base image")
    with Image.open(io.BytesIO(base_png), formats=["PNG"]) as base:
        if base.size != (ref["width"], ref["height"]) or base.width * base.height > MAX_PIXELS:
            raise ValueError("Wrong delta dimensions")
        length = base.width * base.height * 4
        decoder = zlib.decompressobj()
        try:
            data = decoder.decompress(packed, length + 1)
        except zlib.error as error:
            raise ValueError("Damaged delta stream") from error
        if len(data) != length or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("Invalid delta length")
        pixels = ImageChops.add_modulo(base.convert("RGBA"), Image.frombytes("RGBA", base.size, data))
        if pixel_hash(pixels) != ref["rgba_sha256"]:
            raise ValueError("Recovered pixels differ")
        out = io.BytesIO()
        pixels.save(out, format="PNG")
        return out.getvalue()
