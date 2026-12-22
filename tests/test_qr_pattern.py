#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_qr_pattern.py - QR方式/信号方式のパターン判別と検査サイクルのテスト（画面・カメラ・GPIOなし）"""

import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from modules import settings as settings_module  # noqa: E402
from modules.app import InspectionSystem  # noqa: E402
from modules.qr_reader import QRReader  # noqa: E402
from tests.test_qr_reader import blank, put_qr  # noqa: E402


class FakeQRCamera:
    """読むたびに指定の画像を返すカメラ。texts の要素: 文字列 / None(QRなし) / "FAIL"(映像なし)"""

    def __init__(self):
        self.current = None
        self.reads = 0

    def read(self, discard_stale=False):
        self.reads += 1
        if self.current == "FAIL":
            return None
        return blank() if self.current is None else put_qr(blank(), self.current, 200, 120)

    def close(self):
        pass


class SyncThread(threading.Thread):
    """画像・CSVの非同期保存を、テスト中は同期実行にする"""

    def start(self):
        self.run()


def make_app(tmp, mode="qr", run_mode="inspection", **system):
    """画面やハードウェアを起動せずに検査ロジックだけを動かす"""
    a = InspectionSystem.__new__(InspectionSystem)
    cond = {"conditions": {"cam_1": [{"class": "object", "count": "1"}]}}
    pat = lambda name, pins: {"name": name, "pin_condition": pins, "stages": {"t1": cond, "t2": cond}}  # noqa: E731
    a.settings = mock.Mock()
    a.settings.data = {
        "cameras": [{"id": "cam_1", "name": "カメラ 1", "index": 0}],
        "gpio": {"triggers": [{"id": "t1", "name": "T1", "pin": 22}, {"id": "t2", "name": "T2", "pin": 4}],
                 "pattern_pins": [{"id": "s1", "name": "P1", "pin": 5}], "outputs": {}},
        "pattern_input": {"mode": mode, "camera": {"index": 1}, "roi": [0.1, 0.1, 0.9, 0.9],
                          "read_timeout_sec": 0.3},
        "patterns": {"p1": pat("J69", [1]), "p2": pat("左ドア", [0])},
        "pattern_order": ["p1", "p2"],
        "inference": {"mode": run_mode, "max_retries": 1, "burst_interval": 0},
        "storage": {"results_dir": str(tmp), "res_record_skip": "保存しない"},
        "system": {"commit_half_step": False, "delay_cycles": 0, **system},
    }
    a.logger = logging.getLogger("test")
    a.root = mock.Mock()
    a.lbl_input_mode = mock.Mock()
    a.v_pat_name = mock.Mock()
    a.v_commit = mock.Mock()
    a.update_status = mock.Mock()
    a._activate_ng_output = mock.Mock()
    a._activate_ok_or_skip_output = mock.Mock()
    a._play_ng_buzzer = mock.Mock()
    a._capture_burst_images = lambda n, i: [[("cam_1", "カメラ 1", blank(80))] for _ in range(n)]
    a.model = None  # モックモードでモデルなし = 必ず object を1個検出するシミュレーション
    a._is_simulation_mode = lambda: True  # Raspberry Pi 上でテストしても同じ結果にする
    a.out_ok = a.out_ng = a.out_skip = a.out_busy = None
    a._output_lock = threading.Lock()
    a.trigger_queue = app_module.queue.Queue()
    a.commit_number = 1.0
    a.ng_history, a.delay_pattern_queue, a.inputs = [], [], {}
    a.elapsed_cycles, a.cycle_is_delayed_skip = 0.0, False
    a.cycle_active_pat_id = a.door_latch_pat_id = None
    a.cycle_fired_trigs, a.cycle_trig_idx = set(), 0
    a.inspecting = False
    a.qr_camera, a.qr_reader = FakeQRCamera(), QRReader()
    a.qr_errors, a._qr_error_seq = {}, 0
    a.rec_counter = app_module.RecCounter()
    return a


class CycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, value in ((app_module.threading, SyncThread),):
            p = mock.patch.object(target, "Thread", value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(app_module.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def cycle(self, a, text):
        """1サイクル（2トリガー）を実行し、(OK回数, SKIP回数, NG回数) を返す"""
        a.qr_camera.current = text
        a._activate_ng_output.reset_mock()
        a._activate_ok_or_skip_output.reset_mock()
        for t in ("t1", "t2"):
            a.process_inspection(t)
        kinds = [c.args[0] for c in a._activate_ok_or_skip_output.call_args_list]
        return kinds.count("ok"), kinds.count("skip"), a._activate_ng_output.call_count

    def qr_images(self):
        return sorted(p.name for p in (self.tmp / "images" / "NG").glob("NG_QR未登録_QRカメラ_*"))

    def test_registered(self):
        a = make_app(self.tmp)
        self.assertEqual(self.cycle(a, "J69"), (2, 0, 0))
        a.v_pat_name.set.assert_called_with("J69")
        self.assertEqual(self.cycle(a, "左ドア"), (2, 0, 0))
        a.v_pat_name.set.assert_called_with("左ドア")
        self.assertEqual(a.commit_number, 3.0)

    def test_no_qr_is_skip_not_error(self):
        a = make_app(self.tmp)
        self.assertEqual(self.cycle(a, None), (0, 2, 0))
        self.assertEqual(self.qr_images(), [])
        self.assertEqual(a.ng_history, [])
        a._play_ng_buzzer.assert_not_called()

    def test_unregistered_is_ng_on_all_triggers(self):
        a = make_app(self.tmp)
        self.assertEqual(self.cycle(a, "XYZ"), (0, 0, 2))
        self.assertEqual(self.qr_images(), ["NG_QR未登録_QRカメラ_T1_0001_0.00.jpg"])
        self.assertEqual(a.commit_number, 2.0)
        self.assertEqual(a.qr_errors, {})  # 画像の記録が残り続けない
        # NG履歴のダブルクリックと同じ検索条件で見つかる
        commit = a.ng_history[0]["commit_str"]
        self.assertIn("NG_QR未登録_QRカメラ_T1_0001_0.00.jpg",
                      [p.name for p in (self.tmp / "images" / "NG").glob(f"NG_*_{commit}_*")])
        csv_text = next((self.tmp / "csv").glob("*.csv")).read_text(encoding="utf-8-sig")
        self.assertIn("QR未登録: XYZ", csv_text)
        # 次のサイクルは読み直す
        self.assertEqual(self.cycle(a, "J69"), (2, 0, 0))

    def test_qr_is_read_once_per_cycle(self):
        a = make_app(self.tmp)
        self.cycle(a, "J69")
        self.assertEqual(a.qr_camera.reads, 1)

    def test_camera_failure_is_ng(self):
        a = make_app(self.tmp)
        self.assertEqual(self.cycle(a, "FAIL"), (0, 0, 2))
        a.qr_camera = None
        self.assertEqual(a._read_qr_text(), (None, None, False))
        self.assertEqual(self.qr_images(), [])

    def test_delay_outputs_ng_on_matching_cycle(self):
        a = make_app(self.tmp, delay_cycles=1)
        self.assertEqual(self.cycle(a, "XYZ"), (0, 2, 0))  # 読取時はブザーのみ
        a._play_ng_buzzer.assert_called_once()
        self.assertEqual(self.qr_images(), [])
        self.assertEqual(self.cycle(a, "J69"), (0, 0, 2))  # XYZ の車
        self.assertEqual(self.qr_images(), ["NG_QR未登録_QRカメラ_T1_0002_0.00.jpg"])
        self.assertEqual(self.cycle(a, None), (2, 0, 0))   # J69 の車
        self.assertEqual(self.cycle(a, "J69"), (0, 2, 0))  # QRなしの車
        self.assertEqual(a.qr_errors, {})

    def test_door_line_rr_inherits_fr(self):
        a = make_app(self.tmp, commit_half_step=True)
        self.assertEqual(self.cycle(a, "XYZ"), (0, 0, 2))
        self.assertEqual(self.cycle(a, "J69"), (0, 0, 2))  # Rr は Fr を引き継ぎ、読み直さない
        self.assertEqual(self.qr_images(), ["NG_QR未登録_QRカメラ_T1_0001Fr_0.00.jpg",
                                            "NG_QR未登録_QRカメラ_T1_0001Rr_0.00.jpg"])
        self.assertEqual(self.cycle(a, "J69"), (2, 0, 0))
        self.assertEqual(a.qr_errors, {})

    def test_recording_mode_has_no_ng(self):
        a = make_app(self.tmp, run_mode="recording")
        self.assertEqual(self.cycle(a, "XYZ"), (0, 0, 0))
        self.assertEqual(self.qr_images(), [])
        self.assertFalse((self.tmp / "images" / "REC").exists())  # res_record_skip = 保存しない

    def test_signal_mode_unchanged(self):
        a = make_app(self.tmp, mode="signal")
        pin = mock.Mock(is_active=True)
        a.inputs["sel_s1"] = pin
        self.assertEqual(self.cycle(a, "XYZ"), (2, 0, 0))
        a.v_pat_name.set.assert_called_with("J69")
        self.assertEqual(a.qr_camera.reads, 0)
        a.settings.data["patterns"]["p2"]["pin_condition"] = [1]
        pin.is_active = False
        self.assertEqual(self.cycle(a, "J69"), (0, 2, 0))


class FilenameConfidenceTest(unittest.TestCase):
    COND = [{"class": "part", "count": "1"}]

    def conf(self, scores, cond=None):
        return InspectionSystem._filename_confidence(scores, self.COND if cond is None else cond)

    def test_rules(self):
        self.assertEqual(self.conf([("part", 0.3), ("part", 0.12)]), 0.3)
        self.assertEqual(self.conf([("part", 0.05)]), 0.05)
        self.assertEqual(self.conf([("part", 0.049)]), 0.0)
        self.assertEqual(self.conf([]), 0.0)
        self.assertEqual(self.conf([("part", 0.2), ("other", 0.9)]), 0.2)       # 条件外のクラスは無視
        self.assertEqual(self.conf([("part", 0.2), ("other", 0.9)], [{"class": ""}]), 0.9)

    def test_filename_only(self):
        """しきい値未満でもファイル名には値が入り、判定とCSVは従来どおり"""
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(app_module.threading, "Thread", SyncThread), \
                mock.patch.object(app_module.time, "sleep"):
            a = make_app(d, mode="signal")
            a.inputs["sel_s1"] = mock.Mock(is_active=True)
            a.model = mock.Mock()
            plotted = mock.Mock(**{"plot.return_value": blank(80)})
            a._predict_yolo = lambda *args: (plotted, [("object", 0.31)])  # しきい値 0.5
            saved = []
            a.save_result_images = lambda kind, *args, **kw: saved.append((kind, kw["confidence"]))
            a.process_inspection("t1")
            self.assertEqual(saved, [("NG", 0.31), ("NG_RAW", 0.31)])
            row = next((Path(d) / "csv").glob("*.csv")).read_text(encoding="utf-8-sig").splitlines()[1]
            self.assertTrue(row.endswith(",0,NG,0.00"), row)


class SettingsTest(unittest.TestCase):
    def test_old_settings_default_to_signal(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            Path(path).write_text(json.dumps({"cameras": [], "pattern_order": []}), encoding="utf-8")
            with mock.patch.object(settings_module, "SETTINGS_FILE", path):
                data = settings_module.SettingsManager().data
        self.assertEqual(data["pattern_input"]["mode"], "signal")
        self.assertEqual(data["pattern_input"]["capture_res"], "1280x720")


if __name__ == "__main__":
    unittest.main()
