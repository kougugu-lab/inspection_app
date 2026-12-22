#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_ng_buzzer.py - NGブザーが止まる条件のテスト（画面・カメラ・GPIOなし。音は出さない）

NGブザーはNG信号と同じ扱いにする。指定時間の経過か停止操作だけで止まり、次のOKでは止まらない。
"""

import os
import sys
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from tests import test_judge_failsafe as base  # noqa: E402


class FakeOutput:
    lit = False

    def on(self):
        self.lit = True

    def off(self):
        self.lit = False


def write_wav(path, sec):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x10" * int(22050 * sec))
    return str(path)


@unittest.skipUnless(app_module.PYGAME_AVAILABLE, "pygame がありません")
class NgBuzzerTest(unittest.TestCase):
    def setUp(self):
        base.FailsafeTest.setUp(self)
        p = mock.patch.dict(os.environ, {"SDL_AUDIODRIVER": "dummy"})
        p.start()
        self.addCleanup(p.stop)
        self.mixer = app_module.pygame.mixer
        self.mixer.quit()
        self.addCleanup(self.mixer.quit)
        # NG音は0.1秒なので、0.4秒後も鳴っていれば繰り返し再生中と分かる
        self.ng_wav = write_wav(self.tmp / "ng.wav", 0.1)
        self.ok_wav = write_wav(self.tmp / "ok.wav", 0.2)

    def make(self, *results, **inference):
        """results は1回の検査ごとの検出結果。FOUND ならOK、空ならNG"""
        a = base.FailsafeTest.make(self, base.FailsafeTest.ONE, predict=list(results))
        for name in ("_activate_ng_output", "_activate_ok_or_skip_output", "_play_ng_buzzer"):
            a.__dict__.pop(name)  # テスト用の差し替えを外し、本来の処理を使う
        a.out_ok, a.out_ng = FakeOutput(), FakeOutput()
        a.settings.data["inference"].update(buzzer_path=self.ng_wav, ok_buzzer_path=self.ok_wav, **inference)
        self.addCleanup(a.stop_buzzer)
        return a

    OK, NG = base.FailsafeTest.FOUND, []

    @staticmethod
    def wait(sec):
        threading.Event().wait(sec)

    def ng_sounding(self):
        return self.mixer.music.get_busy()

    def test_hold_survives_ok_until_stopped(self):
        a = self.make(self.NG, self.OK, ng_output_hold=True)
        a.process_inspection("t1")
        a.process_inspection("t1")
        self.assertTrue(self.mixer.get_busy(), "OK音も鳴ること")
        self.wait(0.5)
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (True, True))
        a.stop_buzzer()
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (False, False))

    def test_timed_buzzer_stops_with_signal(self):
        a = self.make(self.NG, self.OK, ng_output_time=0.8)
        a.process_inspection("t1")
        a.process_inspection("t1")
        self.wait(0.4)
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (True, True))
        self.wait(0.8)
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (False, False))

    def test_second_ng_extends_buzzer(self):
        a = self.make(self.NG, self.NG, ng_output_time=0.8)
        a.process_inspection("t1")
        self.wait(0.5)
        a.process_inspection("t1")
        self.wait(0.5)
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (True, True))
        self.wait(0.7)
        self.assertEqual((a.out_ng.lit, self.ng_sounding()), (False, False))

    def test_buzzer_time_without_ng_pin(self):
        """NG出力ピンが未設定でも、ブザーは設定時間で止まる"""
        a = self.make(self.NG, ng_output_time=0.3)
        a.out_ng = None
        a.process_inspection("t1")
        self.assertTrue(self.ng_sounding())
        self.wait(0.7)
        self.assertFalse(self.ng_sounding())

    def test_ng_stops_ok_sound(self):
        a = self.make(self.OK, self.NG, ng_output_hold=True)
        a.process_inspection("t1")
        self.assertTrue(self.mixer.get_busy())
        self.assertFalse(self.ng_sounding())
        a.process_inspection("t1")
        self.assertFalse(self.mixer.get_busy())
        self.assertTrue(self.ng_sounding())


if __name__ == "__main__":
    unittest.main()
