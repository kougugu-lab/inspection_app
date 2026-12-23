#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_commit_auto.py - QR方式でコミット番号を生産情報から文字認識で読み取るときの検査サイクルのテスト
（画面・カメラ・GPIOなし。OCRは実際の Tesseract を使い、無い環境ではスキップ）
"""

import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from modules import commit_ocr  # noqa: E402
from tests.test_qr_pattern import make_app  # noqa: E402
import threading  # noqa: E402
from tests.test_qr_reader import blank, put_qr  # noqa: E402
from tests.test_commit_ocr import _font  # noqa: E402

COMMIT_ROI = [0.1, 0.70, 0.9, 0.98]


class SyncThread(threading.Thread):
    """
    画像・CSVの非同期保存を、テスト中は同期実行にする。
    pytesseract も内部でスレッドを使い join するため、join は何もしない
    （test_qr_pattern の SyncThread のままだと「開始前のスレッドを join」となり OCR が失敗する）。
    """

    def start(self):
        self.run()

    def join(self, timeout=None):
        return None


def label_frame(qr_text, number):
    """上にQR、下に4桁の番号を印字した生産情報の画像。number=None なら番号なし"""
    frame = blank()
    if qr_text:
        put_qr(frame, qr_text, 200, 120)
    if number is not None:
        font = _font(80)
        if font is None:
            cv2.putText(frame, str(number), (200, 440), cv2.FONT_HERSHEY_DUPLEX, 3.0, (0, 0, 0), 6)
        else:
            im = Image.fromarray(frame)
            ImageDraw.Draw(im).text((200, 360), str(number), fill=(0, 0, 0), font=font)
            frame = np.array(im)
    return frame


class FakeLabelCamera:
    """
    current = (QRの内容, 番号) を返すカメラ。
    numbers_per_read を指定すると、読むたびに番号を順に変える（1枚目は番号が読めない、など）。
    """

    def __init__(self):
        self.current = (None, None)
        self.numbers_per_read = None
        self.reads = 0

    def read(self, discard_stale=False):
        self.reads += 1
        text, number = self.current
        if self.numbers_per_read:
            number = self.numbers_per_read.pop(0)
        return label_frame(text, number)

    def close(self):
        pass


def make_ocr_app(tmp, **system):
    a = make_app(tmp, **system)
    a.settings.data["pattern_input"]["commit"] = {"mode": "ocr", "roi": COMMIT_ROI, "lang": "eng",
                                                  "tessdata_dir": ""}
    a.settings.data["pattern_input"]["read_timeout_sec"] = 2.0
    a.qr_camera = FakeLabelCamera()
    return a


@unittest.skipUnless(commit_ocr.check_available()[0], "Tesseract（eng）が無い環境")
class CommitAutoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, name, value in ((app_module.threading, "Thread", SyncThread),
                                    (app_module.time, "sleep", mock.Mock())):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def cycle(self, a, text, number):
        """1サイクル（2トリガー）を実行し、そのサイクルのコミット番号（ファイル名の表記）を返す"""
        a.qr_camera.current = (text, number)
        a.process_inspection("t1")
        commit = a.get_commit_str()
        a.process_inspection("t2")
        return commit

    def test_label_number_is_used(self):
        a = make_ocr_app(self.tmp)
        a.commit_number = 50.0   # 起動時に入れた番号ではなく、生産情報の番号を使う
        self.assertEqual(self.cycle(a, "J69", "0123"), "0123")
        self.assertEqual(self.cycle(a, "J69", "0124"), "0124")
        self.assertEqual(a._commit_disp[0], "読取 0124")

    def test_read_failure_continues_with_plus_one(self):
        a = make_ocr_app(self.tmp)
        self.assertEqual(self.cycle(a, "J69", "0123"), "0123")
        with self.assertLogs("test", level="WARNING") as log:
            self.assertEqual(self.cycle(a, "J69", None), "0124")
        self.assertIn("コミット読取失敗（推定 0124 で続行）", "\n".join(log.output))
        self.assertEqual(a._commit_disp, ("推定 0124（読取失敗）", app_module.COLOR_WARNING))
        self.assertEqual(self.cycle(a, "J69", "0125"), "0125")

    def test_jump_uses_read_number_and_warns(self):
        a = make_ocr_app(self.tmp)
        self.assertEqual(self.cycle(a, "J69", "0123"), "0123")
        with self.assertLogs("test", level="WARNING") as log:
            self.assertEqual(self.cycle(a, "J69", "0130"), "0130")
        self.assertIn("コミット番号が飛びました（予想 0124 → 読取 0130）", "\n".join(log.output))
        self.assertEqual(a._commit_disp[0], "飛び 0124→0130")

    def test_unknown_until_first_read(self):
        a = make_ocr_app(self.tmp)
        a.set_commit_unknown()
        self.assertEqual(a.get_commit_str(for_ui=True), "----")
        self.assertEqual(self.cycle(a, "J69", None), "0000")      # 番号未確定は 0000 で記録
        self.assertEqual(self.cycle(a, "J69", "0050"), "0050")    # 最初に読めた番号から始まる（飛びの警告なし）
        self.assertEqual(a._commit_disp[0], "読取 0050")
        self.assertEqual(self.cycle(a, "J69", None), "0051")

    def test_retry_within_time_limit(self):
        a = make_ocr_app(self.tmp)
        a.qr_camera.numbers_per_read = [None, None, "0777"]      # 3枚目で番号が読める
        self.assertEqual(self.cycle(a, "J69", None), "0777")
        self.assertEqual(a.qr_camera.reads, 3)

    def test_no_qr_does_not_read_number(self):
        a = make_ocr_app(self.tmp)
        self.assertEqual(self.cycle(a, "J69", "0123"), "0123")
        self.assertEqual(self.cycle(a, None, "0999"), "0124")      # QRなし(SKIP)のワークはトリガーで歩進

    def test_unregistered_qr_still_reads_number(self):
        a = make_ocr_app(self.tmp)
        self.assertEqual(self.cycle(a, "XYZ", "0321"), "0321")
        names = [p.name for p in (self.tmp / "images" / "NG").glob("NG_QR未登録_QRカメラ_*")]
        self.assertEqual(names, ["NG_QR未登録_QRカメラ_T1_0321_0.00.jpg"])

    def test_delay_keeps_number_with_its_car(self):
        a = make_ocr_app(self.tmp, delay_cycles=1)
        a.set_commit_unknown()
        self.assertEqual(self.cycle(a, "J69", "0100"), "0000")    # 蓄積中（まだどの車も検査しない）
        self.assertEqual(self.cycle(a, "左ドア", "0101"), "0100")  # J69 の車 = 0100
        a.v_pat_name.set.assert_called_with("J69")
        self.assertEqual(self.cycle(a, "J69", "0102"), "0101")    # 左ドアの車 = 0101
        a.v_pat_name.set.assert_called_with("左ドア")

    def test_delay_queue_reset_clears_numbers(self):
        a = make_ocr_app(self.tmp, delay_cycles=1)
        self.cycle(a, "J69", "0100")
        self.assertEqual(a.delay_commit_queue, [100])
        a.reset_delay_pattern_queue()
        self.assertEqual(a.delay_commit_queue, [])

    def test_door_line_rr_uses_fr_number(self):
        a = make_ocr_app(self.tmp, commit_half_step=True)
        a.set_commit_unknown(start_rr=False)
        self.assertEqual(self.cycle(a, "J69", "0200"), "0200Fr")
        self.assertEqual(self.cycle(a, "J69", "0999"), "0200Rr")  # Rr は読み直さず Fr と同じ番号
        self.assertEqual(self.cycle(a, "J69", "0201"), "0201Fr")

    def test_door_line_start_with_rr(self):
        a = make_ocr_app(self.tmp, commit_half_step=True)
        a.set_commit_unknown(start_rr=True)
        self.assertEqual(a.get_commit_str(for_ui=True), "---- Rr")
        self.assertEqual(self.cycle(a, "J69", "0300"), "0300Rr")  # 起動直後の Rr はそのワークのラベルを読む
        self.assertEqual(self.cycle(a, "J69", "0301"), "0301Fr")

    def test_door_line_delay_ignores_rr_reads(self):
        a = make_ocr_app(self.tmp, commit_half_step=True, delay_cycles=1)
        a.set_commit_unknown()
        self.assertEqual(self.cycle(a, "J69", "0400"), "0000Fr")  # 蓄積中
        self.assertEqual(self.cycle(a, "J69", "0999"), "0000Rr")  # 蓄積中（Rr の読取）
        self.assertEqual(self.cycle(a, "J69", "0401"), "0400Fr")  # 1台前の Fr の番号
        self.assertEqual(self.cycle(a, "J69", "0888"), "0400Rr")  # Rr の読取結果は使わない

    def test_count_mode_unchanged(self):
        a = make_ocr_app(self.tmp)
        a.settings.data["pattern_input"]["commit"]["mode"] = "count"
        a.commit_number = 7.0
        self.assertEqual(self.cycle(a, "J69", "0123"), "0007")
        self.assertEqual(self.cycle(a, "J69", "0124"), "0008")
        self.assertIsNone(a._commit_disp)

    def test_signal_mode_ignores_commit_ocr(self):
        a = make_ocr_app(self.tmp, mode="signal")
        a.inputs["sel_s1"] = mock.Mock(is_active=True)
        a.commit_number = 7.0
        self.assertEqual(self.cycle(a, "J69", "0123"), "0007")
        self.assertEqual(a.qr_camera.reads, 0)

    def test_ocr_unavailable_falls_back_to_counting(self):
        a = make_ocr_app(self.tmp)
        a.commit_number = 7.0
        with mock.patch.object(app_module.commit_ocr, "check_available", return_value=(False, "Tesseract なし")):
            with self.assertLogs("test", level="WARNING") as log:
                self.assertEqual(self.cycle(a, "J69", "0123"), "0007")
        self.assertIn("トリガーで歩進する方式で動作します", "\n".join(log.output))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()
