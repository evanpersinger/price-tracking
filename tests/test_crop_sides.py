"""Cropping the background off the left and right of a receipt photo before the model reads it."""

import base64
import io

import pytesseract
import pytest
from PIL import Image

import extract_receipt


def a_photo() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (1000, 2000), "white").save(buffer, format="PNG")
    return base64.standard_b64encode(buffer.getvalue()).decode()


def find_words(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    """Tesseract finds count words, all between 400 and 600 pixels from the left."""
    data = {"left": [400] * count, "width": [200] * count, "conf": [90] * count, "text": ["BREAD"] * count}
    monkeypatch.setattr(pytesseract, "image_to_data", lambda *args, **kwargs: data)


def test_the_sides_are_cropped_and_the_full_height_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    find_words(monkeypatch, 20)

    cropped = Image.open(io.BytesIO(base64.standard_b64decode(extract_receipt._crop_sides(a_photo()))))

    assert cropped.size == (360, 2000)  # the 200 pixels of words plus 80 of padding on each side


def test_too_few_words_leaves_the_photo_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    find_words(monkeypatch, 3)
    photo = a_photo()

    assert extract_receipt._crop_sides(photo) == photo


def test_a_missing_tesseract_leaves_the_photo_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: object, **kwargs: object) -> dict:
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(pytesseract, "image_to_data", missing)
    photo = a_photo()

    assert extract_receipt._crop_sides(photo) == photo
