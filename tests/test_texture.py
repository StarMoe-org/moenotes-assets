import io
import random
import unittest
import zlib

from PIL import Image

from updater.texture import pack_delta, pixel_hash, restore_delta


def png(image, level=6):
    output = io.BytesIO()
    image.save(output, format="PNG", compress_level=level)
    return output.getvalue()


class TextureTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("RGBA", (32, 16), (255, 0, 19, 128))
        self.base = png(self.image)
        self.image.putpixel((10, 8), (0, 255, 21, 0))
        self.packed, self.ref = pack_delta(self.base, png(self.image))

    def test_round_trip_checks_pixels_including_transparent_colors(self):
        alternate = png(self.image, 0)
        self.assertNotEqual(png(self.image), alternate)
        self.assertEqual(pack_delta(self.base, alternate), (self.packed, self.ref))
        with Image.open(io.BytesIO(restore_delta(self.base, self.packed, self.ref))) as recovered:
            self.assertEqual(recovered.tobytes(), self.image.tobytes())
            self.assertEqual(recovered.size, self.image.size)
            self.assertEqual(pixel_hash(recovered), self.ref["rgba_sha256"])
            self.assertNotEqual(pixel_hash(recovered), pixel_hash(Image.frombytes("RGBA", (16, 32), recovered.tobytes())))

    def test_rejects_mismatched_base_size_pixels_or_stream(self):
        for change in (dict(base="0" * 64), dict(width=16, height=32), dict(rgba_sha256="1" * 64)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                restore_delta(self.base, self.packed, {**self.ref, **change})
        for data in (self.packed[:-1], self.packed + b"x", b"broken", zlib.compress(bytes(32 * 16 * 4 + 1)),
                     zlib.compress(bytes(32 * 16 * 4)), zlib.compress(bytes(4))):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                restore_delta(self.base, data, self.ref)

    def test_large_delta_keeps_the_smaller_png(self):
        noisy = Image.frombytes("RGBA", (32, 16), random.Random(0).randbytes(32 * 16 * 4))
        self.assertIsNone(pack_delta(png(noisy), self.base))
        with self.assertRaises(ValueError):
            pack_delta(self.base, png(noisy.resize((16, 16))))
