#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_qr_reader.py - QR読取・名称照合・QR画像出力の単体テスト（合成画像）"""

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import qr_reader as qr  # noqa: E402

ROI = [0.1, 0.1, 0.9, 0.9]


def put_qr(frame, text, x, y, size=200, invert=False):
    img = cv2.resize(qr.make_qr_image(text), (size, size), interpolation=cv2.INTER_AREA)
    if invert:
        img = 255 - img
    frame[y:y + size, x:x + size] = img[..., None]
    return frame


def blank(value=255):
    return np.full((480, 640, 3), value, np.uint8)


class TestRead(unittest.TestCase):
    def setUp(self):
        self.reader = qr.QRReader()

    def read(self, frame, roi=ROI, **kw):
        return self.reader.read_qr(frame, roi, **kw)[0]

    def test_empty(self):
        self.assertIsNone(self.read(None))
        self.assertIsNone(self.read(blank(0)))

    def test_standard_and_position(self):
        text, pts = self.reader.read_qr(put_qr(blank(), "J69", 100, 120), ROI)
        self.assertEqual(text, "J69")
        np.testing.assert_allclose(pts.mean(axis=0), (200, 220), atol=6)

    def test_inverted(self):
        self.assertEqual(self.read(put_qr(blank(0), "J69", 100, 100, invert=True)), "J69")

    def test_uneven_illumination(self):
        frame = put_qr(blank(128), "J69", 100, 100)
        grad = np.tile(np.linspace(0, 160, 640, dtype=np.uint8), (480, 1))
        frame = cv2.addWeighted(frame, 0.6, cv2.merge([grad] * 3), 0.4, 0)
        self.assertEqual(self.read(frame), "J69")

    def test_overflowing_roi(self):
        """中心が範囲内なら、一部がはみ出していても読める"""
        frame = put_qr(blank(), "J69", 100, 100, 150)
        self.assertEqual(self.read(frame, [100 / 640, 100 / 480, 250 / 640, 210 / 480]), "J69")

    def test_ignores_qr_outside_roi(self):
        roi = [0.0, 0.0, 0.5, 1.0]
        self.assertIsNone(self.read(put_qr(blank(), "NEXT", 330, 100), roi))
        both = put_qr(put_qr(blank(), "NEXT", 330, 100), "MINE", 60, 100)
        self.assertEqual(self.read(both, roi), "MINE")

    def test_deadline_stops_early(self):
        noise = np.random.default_rng(0).integers(0, 255, (720, 1280, 3), np.uint8)
        with mock.patch.object(self.reader, "_decode", return_value=[]) as dec:
            self.assertIsNone(self.read(noise, deadline=time.monotonic() - 1))
        self.assertEqual(dec.call_count, 1)

    def test_opencv_only(self):
        with mock.patch.object(qr, "HAS_PYZBAR", False):
            for name in ("J69", "左ドア"):
                self.assertEqual(self.read(put_qr(blank(), name, 100, 100)), name)

    def test_zbar_mojibake_is_repaired(self):
        garbled = "検査".encode("utf-8").decode("cp932").encode("utf-8")
        self.assertEqual(qr.QRReader._bytes_to_text(garbled), "検査")
        self.assertEqual(qr.QRReader._bytes_to_text("検査".encode("utf-8")), "検査")


class TestNames(unittest.TestCase):
    DATA = {"pattern_order": ["a", "b"],
            "patterns": {"a": {"name": "J12ﾀｰﾝ"}, "b": {"name": "J69"}, "old": {"name": "OLD"}}}

    def test_find(self):
        find = lambda t: qr.find_pattern_by_name(self.DATA, t)  # noqa: E731
        self.assertEqual(find("J12ﾀｰﾝ"), "a")
        self.assertEqual(find(" Ｊ１２ターン "), "a")
        self.assertIsNone(find("j69"))
        self.assertIsNone(find("OLD"))  # pattern_order にない削除済みパターン
        self.assertIsNone(find(""))

    def test_validate(self):
        self.assertIsNone(qr.validate_pattern_names(["J69", "左ドア"]))
        for bad in (["A", "Ａ"], ["A", "a"], ["A/B"], [" "], ["A."], ["A\nB"]):
            self.assertIsNotNone(qr.validate_pattern_names(bad), bad)


class TestExport(unittest.TestCase):
    def test_export_and_overwrite(self):
        names = ["J69", "J12ﾀｰﾝ", "パターン 1", "左ドア検査"]
        with tempfile.TemporaryDirectory() as d:
            stale = Path(d) / "J69.png"
            stale.write_bytes(b"old")
            done, failed = qr.export_qr_images(names, d)
            self.assertEqual((done, failed), (names, []))
            self.assertEqual({p.name for p in Path(d).iterdir()}, {f"{n}.png" for n in names})
            self.assertTrue(stale.read_bytes().startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
