#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_rec_counter.py - 撮影モードの枚数集計のテスト（画面・カメラ・GPIOなし）"""

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from modules import rec_counter as rec_module  # noqa: E402
from modules.rec_counter import RecCounter, build_rows, expected_targets  # noqa: E402
from tests.test_qr_pattern import SyncThread, make_app  # noqa: E402

T1, T2 = "J69_カメラ 1_T1", "J69_カメラ 1_T2"


def fake_imwrite(path, img):
    """画像の内容は使わないため、空のファイルで代用する"""
    Path(path).write_bytes(b"")
    return True


class ScanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rec = Path(tmp.name) / "REC"

    def put(self, folder, *names):
        (self.rec / folder).mkdir(parents=True, exist_ok=True)
        for n in names:
            (self.rec / folder / n).write_bytes(b"")

    def test_counts_images_per_folder(self):
        self.put("A", "1.jpg", "2.JPG", "3.png", "1.txt", "classes.txt")
        self.put("B")
        (self.rec / "stray.jpg").write_bytes(b"")
        c = RecCounter()
        self.assertFalse(c.ready)
        self.assertTrue(c.scan(self.rec))
        self.assertTrue(c.ready)
        self.assertEqual(c.counts(), {"A": 3, "B": 0})

    def test_missing_folder_is_empty(self):
        c = RecCounter()
        self.assertTrue(c.scan(self.rec))
        self.assertEqual(c.counts(), {})

    def test_overwrite_is_not_counted_twice(self):
        self.put("A", "1.jpg")
        c = RecCounter()
        c.scan(self.rec)
        c.add("A", "1.jpg")
        c.add("A", "2.jpg")
        c.add("C", "1.jpg")
        self.assertEqual(c.counts(), {"A": 2, "C": 1})

    def test_changes_during_scan_are_kept(self):
        self.put("A", "1.jpg", "2.jpg")
        c = RecCounter()
        real = rec_module.os.scandir
        calls = []

        def scandir(path):
            entries = real(path)
            if not calls:  # フォルダを読み始めた後に、保存と削除が起きた
                c.add("NEW", "1.jpg")
                c.discard("A", "2.jpg")
            calls.append(path)
            return entries

        with mock.patch.object(rec_module.os, "scandir", scandir):
            c.scan(self.rec)
        self.assertEqual(c.counts(), {"A": 1, "NEW": 1})

    def test_add_from_many_threads(self):
        c = RecCounter()
        c.scan(self.rec)
        threads = [threading.Thread(target=lambda i=i: [c.add("A", f"{i}_{k}.jpg") for k in range(200)])
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(c.counts(), {"A": 1600})


class AppCountTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (mock.patch.object(app_module.threading, "Thread", SyncThread),
                  mock.patch.object(app_module.time, "sleep"),
                  mock.patch.object(app_module.cv2, "imwrite", side_effect=fake_imwrite)):
            started = p.start()
            self.addCleanup(p.stop)
        self.imwrite = started

    def make(self, pin=True, **kw):
        a = make_app(self.tmp, mode="signal", **{"run_mode": "recording", **kw})
        a.inputs["sel_s1"] = mock.Mock(is_active=pin)
        a.settings.data["inference"]["max_retries"] = 3
        return a

    def cycle(self, a):
        for t in ("t1", "t2"):
            a.process_inspection(t)

    def test_saved_images_are_added(self):
        a = self.make()
        self.cycle(a)
        self.assertEqual(a.rec_counter.counts(), {T1: 3, T2: 3})
        self.cycle(a)
        self.assertEqual(a.rec_counter.counts(), {T1: 6, T2: 6})
        a.root.after.assert_any_call(0, a.refresh_rec_counts)  # 画面の更新は root.after 経由
        # 数え直しても同じ枚数になる
        again = RecCounter()
        again.scan(self.tmp / "images" / "REC")
        self.assertEqual(again.counts(), a.rec_counter.counts())

    def test_not_saved_images_are_not_added(self):
        a = self.make()
        a.settings.data["storage"]["res_record"] = "保存しない"
        self.cycle(a)
        self.assertEqual(a.rec_counter.counts(), {})
        a = self.make()  # 判定対象外（条件なし）は res_record_skip = 保存しない
        for pat in a.settings.data["patterns"].values():
            pat["stages"] = {}
        self.cycle(a)
        self.assertEqual(a.rec_counter.counts(), {})
        self.imwrite.assert_not_called()

    def test_failed_save_is_not_added(self):
        a = self.make()
        self.imwrite.side_effect = lambda *args: False
        self.cycle(a)
        self.assertEqual(a.rec_counter.counts(), {})

    def test_inspection_mode_is_not_added(self):
        a = self.make(run_mode="inspection")
        self.cycle(a)
        self.assertTrue(self.imwrite.called)
        self.assertEqual(a.rec_counter.counts(), {})

    def test_auto_delete_is_subtracted(self):
        a = self.make()
        self.cycle(a)
        a.running = False
        a.settings.data["storage"].update(auto_delete_enabled=True, max_results_gb=1e-12)
        for f in (self.tmp / "images" / "REC").rglob("*.jpg"):
            f.write_bytes(b"x" * 100)
        a._monitor_storage()
        self.assertEqual(sum(a.rec_counter.counts().values()), 0)


class TargetTest(unittest.TestCase):
    def data(self, **storage):
        a = make_app(".", mode="signal")
        a.settings.data["storage"].update(storage)
        return a.settings.data

    def test_uncollected_targets_come_first(self):
        d = self.data()
        rows, others = build_rows({T1: 5, T2: 2, "旧_カメラ 1_T1": 9, "空": 0}, expected_targets(d))
        self.assertEqual(rows, [(0, "左ドア / カメラ 1 / T1"), (0, "左ドア / カメラ 1 / T2"),
                                (2, "J69 / カメラ 1 / T2"), (5, "J69 / カメラ 1 / T1")])
        self.assertEqual(others, [(9, "旧_カメラ 1_T1")])

    def test_only_targets_that_will_be_saved(self):
        d = self.data()
        d["patterns"]["p1"]["stages"] = {"t1": {"conditions": {"cam_1": [{"class": "a", "count": "1"}]}},
                                         "t2": {"conditions": {"cam_1": []}}}
        d["patterns"]["p2"]["stages"] = {}
        self.assertEqual(list(expected_targets(d)), [T1])
        # 判定対象外も保存する設定: 実際に撮影されるトリガーまでを対象にする
        d["storage"]["res_record_skip"] = "320x240"
        self.assertEqual(list(expected_targets(d)), [T1, T2, "左ドア_カメラ 1_T1"])
        d["storage"]["res_record"] = "保存しない"
        self.assertEqual(expected_targets(d), {})

    def test_door_line_uses_fr_rr_conditions(self):
        d = self.data()
        d["system"]["commit_half_step"] = True
        cond = [{"class": "a", "count": "1"}]
        d["patterns"] = {"p1": {"name": "J69", "stages": {
            "t1": {"conditions": cond, "conditions_fr": {"cam_1": []}, "conditions_rr": {"cam_1": []}},
            "t2": {"conditions": [], "conditions_fr": {"cam_1": []}, "conditions_rr": {"cam_1": cond}}}}}
        self.assertEqual(list(expected_targets(d)), [T2])


if __name__ == "__main__":
    unittest.main()
