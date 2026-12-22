#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_judge_failsafe.py - 判定できないときにOKを出さないことのテスト（画面・カメラ・GPIOなし）

共通アプリ要件 12章「異常時の動作」に対応する。
"""

import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from modules.app import InspectionSystem  # noqa: E402
from modules.constants import COLOR_BG_PANEL, COLOR_NG  # noqa: E402
from tests.test_qr_pattern import SyncThread, make_app  # noqa: E402
from tests.test_qr_reader import blank  # noqa: E402

CAM1, CAM2 = ("cam_1", "カメラ 1"), ("cam_2", "カメラ 2")


def shot(*cams):
    return [(cid, name, blank(80)) for cid, name in cams]


class FailsafeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (mock.patch.object(app_module.threading, "Thread", SyncThread),
                  mock.patch.object(app_module.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def make(self, cond, cams=(CAM1,), shots=None, predict=None):
        """信号方式・1トリガーの検査。predict は1回の推論ごとの [(クラス, 信頼度), ...] または例外を返す"""
        a = make_app(self.tmp, mode="signal")
        d = a.settings.data
        d["cameras"] = [{"id": cid, "name": name, "index": i} for i, (cid, name) in enumerate(cams)]
        d["gpio"]["triggers"] = d["gpio"]["triggers"][:1]
        d["patterns"]["p1"]["stages"] = {"t1": {"conditions": {cid: cond for cid, _ in cams}}}
        a.inputs["sel_s1"] = mock.Mock(is_active=True)
        a._capture_burst_images = lambda n, i: shots if shots is not None else [shot(*cams)]
        if predict is not None:
            a.model = mock.Mock()
            plotted = mock.Mock(**{"plot.return_value": blank(80)})
            effects = [e if isinstance(e, Exception) else (plotted, e) for e in predict]
            a._predict_yolo = mock.Mock(side_effect=effects)
        return a

    def outputs(self, a):
        """1回検査し、(OK回数, SKIP回数, NG回数) を返す"""
        a.process_inspection("t1")
        kinds = [c.args[0] for c in a._activate_ok_or_skip_output.call_args_list]
        return kinds.count("ok"), kinds.count("skip"), a._activate_ng_output.call_count

    def csv_rows(self):
        return next((self.tmp / "csv").glob("*.csv")).read_text(encoding="utf-8-sig").splitlines()[1:]

    def status(self, a):
        return a.update_status.call_args.args

    ONE = [{"class": "part", "count": "1"}]
    ZERO = [{"class": "part", "count": "0"}]
    ANY_ONE = [{"class": "", "count": "1"}]
    FOUND = [("part", 0.9)]

    # --- 1. 一部のカメラの撮影失敗 ---
    def test_missing_camera_is_ng(self):
        a = self.make(self.ONE, (CAM1, CAM2), [shot(CAM1)], [self.FOUND])
        self.assertEqual(self.outputs(a), (0, 0, 1))
        self.assertEqual(len(a.ng_history), 1)
        self.assertEqual(self.status(a), ("NG (映像取得失敗: カメラ 2)", COLOR_NG))
        rows = self.csv_rows()
        self.assertEqual(len(rows), 2)
        self.assertIn("カメラ 1", rows[0])
        self.assertTrue(rows[0].endswith(",OK,0.90"), rows[0])
        self.assertTrue(rows[1].endswith("J69,カメラ 2,映像取得失敗,0,NG,0.00"), rows[1])
        self.assertEqual(a.commit_number, 2.0)

    def test_camera_without_condition_may_be_missing(self):
        """このトリガーで判定しないカメラの撮影失敗は、判定に影響しない"""
        a = self.make(self.ONE, (CAM1, CAM2), [shot(CAM1)], [self.FOUND])
        a.settings.data["patterns"]["p1"]["stages"]["t1"]["conditions"].pop("cam_2")
        self.assertEqual(self.outputs(a), (1, 0, 0))

    def test_camera_recovered_in_later_shot_is_judged(self):
        """1枚目だけ失敗したカメラは、後の撮影分で判定する"""
        shots = [shot(CAM1), shot(CAM1, CAM2)]
        a = self.make(self.ONE, (CAM1, CAM2), shots, [self.FOUND, self.FOUND])
        self.assertEqual(self.outputs(a), (1, 0, 0))
        a = self.make(self.ONE, (CAM1, CAM2), shots, [self.FOUND, []])
        self.assertEqual(self.outputs(a), (0, 0, 1))

    def test_broken_frames_only_is_ng(self):
        broken = [("cam_1", "カメラ 1", np.zeros((0, 0, 3), np.uint8))]
        a = self.make(self.ONE, shots=[broken, broken], predict=[])
        self.assertEqual(self.outputs(a), (0, 0, 1))

    def test_all_cameras_missing_outputs_ng_once(self):
        a = self.make(self.ONE, (CAM1, CAM2), [], [])
        self.assertEqual(self.outputs(a), (0, 0, 1))
        self.assertEqual(len(a.ng_history), 1)
        self.assertEqual(len(self.csv_rows()), 1)

    # --- 2. AIモデルなし ---
    def test_no_model_on_real_machine_is_ng(self):
        for cond in (self.ANY_ONE, self.ZERO):
            with self.subTest(cond=cond), mock.patch.object(app_module.sys, "platform", "linux"):
                a = self.make(cond)
                a.__dict__.pop("_is_simulation_mode", None)  # テスト用の差し替えを外し、本来の判定を使う
                self.assertEqual(self.outputs(a), (0, 0, 1))
                self.assertEqual(self.status(a), ("NG (AIモデル未読込: カメラ 1)", COLOR_NG))

    def test_no_model_on_windows_is_simulation(self):
        with mock.patch.object(app_module.sys, "platform", "win32"), \
                mock.patch.object(app_module, "is_gpio_available", return_value=False):
            a = self.make(self.ANY_ONE)
            a.__dict__.pop("_is_simulation_mode", None)
            self.assertEqual(self.outputs(a), (1, 0, 0))

    def test_reload_failure_discards_old_model(self):
        """設定変更後の読込に失敗したら、以前のモデルで判定を続けない"""
        for path in ("", str(self.tmp / "none.pt")):
            with self.subTest(path=path):
                a = self.make(self.ONE, predict=[self.FOUND])
                a.settings.data["inference"]["model_path"] = path
                with mock.patch.object(app_module, "YOLO_AVAILABLE", True):
                    a.load_model()
                self.assertIsNone(a.model)

    def test_standby_status_shows_missing_model(self):
        a = self.make(self.ONE)
        a.v_mode = mock.Mock(**{"get.return_value": "inspection"})
        a.btn_insp = a.btn_rec = mock.Mock()
        a._is_simulation_mode = lambda: False
        a.update_mode_ui()
        self.assertEqual(self.status(a), ("検査モード 待機中 (AIモデル未読込)", COLOR_NG))
        a.model = mock.Mock()
        a.update_mode_ui()
        self.assertEqual(self.status(a), ("検査モード 待機中", COLOR_BG_PANEL))

    # --- 3. 推論エラー ---
    def test_inference_error_is_ng_even_if_zero_expected(self):
        a = self.make(self.ZERO, predict=[RuntimeError("x")])
        self.assertEqual(self.outputs(a), (0, 0, 1))
        self.assertEqual(self.status(a), ("NG (推論エラー: カメラ 1)", COLOR_NG))
        self.assertTrue(self.csv_rows()[0].endswith("推論エラー,0,NG,0.00"))
        self.assertEqual(len(list((self.tmp / "images" / "NG").glob("*.jpg"))), 1)

    def test_retry_after_inference_error(self):
        """リトライで正常に判定できれば、その結果を使う"""
        two = [shot(CAM1), shot(CAM1)]
        a = self.make(self.ONE, shots=two, predict=[RuntimeError("x"), self.FOUND])
        self.assertEqual(self.outputs(a), (1, 0, 0))
        # 正常に判定したNGは、後のエラーで上書きしない
        a = self.make(self.ONE, shots=two, predict=[[], RuntimeError("x")])
        self.assertEqual(self.outputs(a), (0, 0, 1))
        self.assertEqual(self.status(a), ("NG検出 (J69)", COLOR_NG))

    # --- 正常時は変わらない ---
    def test_normal_results_unchanged(self):
        self.assertEqual(self.outputs(self.make(self.ONE, predict=[self.FOUND])), (1, 0, 0))
        self.assertEqual(self.outputs(self.make(self.ZERO, predict=[[]])), (1, 0, 0))
        self.assertEqual(self.outputs(self.make(self.ONE, predict=[[]])), (0, 0, 1))
        self.assertEqual(self.outputs(self.make([], predict=[])), (0, 1, 0))

    def test_recording_mode_unchanged(self):
        a = self.make(self.ONE, (CAM1, CAM2), [shot(CAM1)])
        a.settings.data["inference"]["mode"] = "recording"
        self.assertEqual(self.outputs(a), (0, 0, 0))
        self.assertEqual(a.ng_history, [])


if __name__ == "__main__":
    unittest.main()
