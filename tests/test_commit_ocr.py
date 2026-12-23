#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
commit_ocr.py（生産情報のコミット番号の文字認識）のテスト

後処理（数字の選び方）は Tesseract なしで確認する。
実際の読取は、Tesseract と英語の言語データがある環境でだけ確認する（無ければスキップ）。
"""

import os
import unittest

import numpy as np

from modules import commit_ocr as co

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover
    Image = None

TESSDATA_06P = os.path.join(os.path.dirname(__file__), "..", "..", "06P_label", "ocr", "model")


def _font(size):
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return None


def make_label(text, size=110, invert=False, noise=0, w=640, h=240):
    """白地に黒い数字の画像（BGR）。invert=True で黒地に白文字"""
    im = Image.new("RGB", (w, h), "white")
    ImageDraw.Draw(im).text((40, 50), text, fill="black", font=_font(size))
    a = np.array(im)[:, :, ::-1].copy()
    if noise:
        rng = np.random.default_rng(0)
        a = np.clip(a.astype(int) + rng.normal(0, noise, a.shape), 0, 255).astype(np.uint8)
    return 255 - a if invert else a


class TestPickDigits(unittest.TestCase):
    """06P_label と同じ後処理（4桁に絞る）と、4桁でないときの扱い"""

    def test_four_digits(self):
        self.assertEqual(co.pick_digits(["0123"], [95]), (123, 95.0, "0123"))

    def test_split_words_are_joined(self):
        value, conf, raw = co.pick_digits(["01", "", "23"], [90, -1, 80])
        self.assertEqual(value, 123)
        self.assertAlmostEqual(conf, 85.0)
        self.assertEqual(raw, "01 23")

    def test_extra_digit_with_low_confidence_is_dropped(self):
        value, _, _ = co.pick_digits(["9", "0123"], [20, 90])
        self.assertEqual(value, 123)

    def test_less_than_four_digits_fails(self):
        self.assertEqual(co.pick_digits(["123"], [95])[0], None)

    def test_zero_is_not_a_commit_number(self):
        self.assertEqual(co.pick_digits(["0000"], [95])[0], None)

    def test_empty_and_negative_confidence_are_ignored(self):
        self.assertEqual(co.pick_digits(["", " ", "12"], [-1, -1, -1]), (None, 0.0, ""))

    def test_format_test_result(self):
        self.assertEqual(co.format_test_result(123, 95.04, "0123"),
                         ("読取OK: 0123", "信頼度: 95.0% | 生文字: '0123'", True))
        self.assertEqual(co.format_test_result(None, 40.0, "12"),
                         ("読取NG", "信頼度: 40.0% | 生文字: '12'", False))
        self.assertEqual(co.format_test_result(None, 0, "", "Tesseract なし")[2], False)


class TestCropAndUnavailable(unittest.TestCase):

    def test_crop_roi(self):
        frame = np.zeros((100, 200, 3), np.uint8)
        self.assertEqual(co.crop_roi(frame, [0.5, 0.5, 1.0, 1.0]).shape, (50, 100, 3))
        self.assertEqual(co.crop_roi(frame, [1.0, 1.0, 0.5, 0.5]).shape, (50, 100, 3))  # 逆向きも可
        self.assertIsNone(co.crop_roi(frame, [0.5, 0.5, 0.51, 0.51]))                    # 小さすぎ
        self.assertIsNone(co.crop_roi(frame, None))
        self.assertIsNone(co.crop_roi(None, [0, 0, 1, 1]))

    def test_unknown_language_returns_reason_without_exception(self):
        co.clear_availability_cache()
        value, conf, raw, err = co.read_commit(np.zeros((50, 50, 3), np.uint8), [0, 0, 1, 1], lang="no_such_lang")
        self.assertIsNone(value)
        self.assertTrue(err)

    def test_missing_pytesseract_returns_reason(self):
        saved = (co.HAS_PYTESSERACT, dict(co._availability_cache))
        try:
            co.HAS_PYTESSERACT = False
            co.clear_availability_cache()
            ok, reason = co.check_available()
            self.assertFalse(ok)
            self.assertIn("pytesseract", reason)
            self.assertEqual(co.read_commit(np.zeros((50, 50, 3), np.uint8), [0, 0, 1, 1])[3], reason)
        finally:
            co.HAS_PYTESSERACT = saved[0]
            co.clear_availability_cache()

    def test_tessdata_option(self):
        self.assertEqual(co._tessdata_option(""), "")
        self.assertIn("--tessdata-dir", co._tessdata_option("/home/quality/venv/model"))
        self.assertIn('"', co._tessdata_option("/path with space/model"))


@unittest.skipUnless(Image is not None and co.check_available()[0], "Tesseract（eng）が無い環境")
class TestReadWithTesseract(unittest.TestCase):
    """実際に Tesseract で読む（このPCで確認）"""

    def setUp(self):
        if _font(40) is None:
            self.skipTest("フォントが無い")

    def read(self, img, roi=(0, 0, 1, 1), **kw):
        return co.read_commit(img, list(roi), **kw)

    def test_black_on_white(self):
        self.assertEqual(self.read(make_label("0123"))[0], 123)

    def test_white_on_black(self):
        self.assertEqual(self.read(make_label("4567", invert=True))[0], 4567)

    def test_noisy(self):
        self.assertEqual(self.read(make_label("8901", noise=40))[0], 8901)

    def test_small_text_in_wide_range(self):
        self.assertEqual(self.read(make_label("1357", size=40))[0], 1357)

    def test_roi_selects_the_number(self):
        img = np.full((480, 640, 3), 255, np.uint8)
        img[240:480] = make_label("2468")
        self.assertEqual(self.read(img, roi=(0, 0.5, 1, 1))[0], 2468)
        self.assertIsNone(self.read(img, roi=(0, 0, 1, 0.45))[0])   # 空白だけの範囲

    def test_three_digits_fail(self):
        self.assertIsNone(self.read(make_label("123"))[0])

    def test_blank_fails(self):
        self.assertIsNone(self.read(np.full((240, 640, 3), 255, np.uint8))[0])

    def test_06p_language_data(self):
        if not os.path.isdir(TESSDATA_06P) or not co.check_available("eng_best", TESSDATA_06P)[0]:
            self.skipTest("06P_label の言語データが無い")
        self.assertEqual(self.read(make_label("0123"), lang="eng_best", tessdata_dir=TESSDATA_06P)[0], 123)


if __name__ == "__main__":
    unittest.main()
