import io
from importlib.metadata import version

from nnnotes import musicdata
from PIL import Image, features

from .texture import MAX_PIXELS


class JacketEncoder:
    def __init__(self):
        self.decoder = {"stage": "android-astc/1", "unitypy": version("UnityPy"),
                        "astc": version("astc-encoder-py"), "pillow": version("Pillow")}
        self.recipe = {
            "stage": "nnnotes.musicdata.jacket_webp/1", "nnnotes": version("nnnotes"),
            "pillow": version("Pillow"), "webp": features.version("webp"),
            "size": musicdata.JACKET_SIZE, "quality": musicdata.JACKET_QUALITY,
        }
        if self.recipe["nnnotes"] != "0.2.7" or not self.recipe["webp"]:
            raise RuntimeError("Install updater/requirements.txt with WebP support")

    def music_input(self, png, texture):
        # The C# and UnityPy ASTC decoders round some channels differently.
        from UnityPy.export import Texture2DConverter

        meta = texture["metadata"]
        width, height, fmt = meta["width"], meta["height"], meta["format"]
        if not (48 <= fmt <= 59 and 0 < width <= 16384 and 0 < height <= 16384 and width * height <= MAX_PIXELS):
            raise ValueError("Invalid Android ASTC texture")
        with Image.open(io.BytesIO(png), formats=["PNG"]) as base:
            if base.size != (width, height):
                raise ValueError("Jacket dimensions differ")
            with Texture2DConverter.parse_image_data(
                texture["data"], width, height, fmt, (0, 0, 0, 0), Texture2DConverter.BuildTarget.Android
            ) as image:
                if image.tobytes() == base.convert("RGBA").tobytes():
                    return png
                out = io.BytesIO()
                image.save(out, format="PNG")
                return out.getvalue()

    def convert(self, png):
        with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
            data = musicdata.jacket_webp(image)
            size = min(max(image.size), self.recipe["size"])
        with Image.open(io.BytesIO(data), formats=["WEBP"]) as result:
            result.load()
            if max(result.size) != size:
                raise ValueError("Unexpected jacket dimensions")
        return data
