#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_loop_recovery.py - 検査中に想定外のエラーが起きても検査を続けることのテスト（画面・カメラ・GPIOなし）

共通アプリ要件 12章「異常時の動作」に対応する。
"""

import logging
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modules import app as app_module  # noqa: E402
from modules.constants import COLOR_NG  # noqa: E402
from tests.test_qr_pattern import SyncThread, make_app  # noqa: E402


class ScriptedQueue:
    """決めた順にトリガーを渡し、なくなったら検査ループを終わらせる"""

    def __init__(self, app, trigs):
        self.app, self.trigs = app, list(trigs)

    def get(self, timeout=None):
        if not self.trigs:
            self.app.running = False
            raise queue.Empty
        return self.trigs.pop(0)

    def empty(self):
        return True


def fail_once(func, times=1):
    """最初の times 回だけ例外を出し、その後は元の処理を呼ぶ"""
    state = {"n": 0}

    def wrapper(*args, **kwargs):
        state["n"] += 1
        if state["n"] <= times:
            raise RuntimeError("テスト用の想定外エラー")
        return func(*args, **kwargs)
    return wrapper


class LoopRecoveryTest(unittest.TestCase):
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

    def make(self, **kwargs):
        a = make_app(self.tmp, mode="signal", **kwargs)
        a.inputs["sel_s1"] = mock.Mock(is_active=True)
        a.running, a.settings_open, a.last_trigger_time = True, False, 0
        a.out_busy = mock.Mock()
        self.events = []
        a._activate_ng_output.side_effect = lambda *x: self.events.append("ng")
        a._activate_ok_or_skip_output.side_effect = lambda kind, *x: self.events.append(kind)
        return a

    def run_loop(self, a, *trigs):
        a.trigger_queue = ScriptedQueue(a, trigs)
        a._main_logic_loop()
        return self.events

    def csv_text(self):
        return next((self.tmp / "csv").glob("*.csv")).read_text(encoding="utf-8-sig")

    def test_error_outputs_ng_and_next_cycle_works(self):
        a = self.make()
        a._inspect_frames = fail_once(a._inspect_frames)
        self.assertEqual(self.run_loop(a, "t1", "t2", "t1", "t2"), ["ng", "ok", "ok", "ok"])
        self.assertEqual((a.commit_number, a.cycle_trig_idx, a.cycle_fired_trigs), (3.0, 0, set()))
        self.assertEqual([h["commit"] for h in a.ng_history], [1.0])
        self.assertIn("検査処理エラー", self.csv_text())
        self.assertFalse(a.inspecting)
        self.assertEqual(a.out_busy.off.call_count, 4)
        self.assertIn(mock.call("NG (検査処理エラー)", COLOR_NG), a.update_status.call_args_list)

    def test_error_on_last_trigger_completes_cycle(self):
        a = self.make()
        original = a._inspect_frames
        calls = iter([original, fail_once(original), original, original])
        a._inspect_frames = lambda *x, **k: next(calls)(*x, **k)
        self.assertEqual(self.run_loop(a, "t1", "t2", "t1", "t2"), ["ok", "ng", "ok", "ok"])
        self.assertEqual((a.commit_number, a.cycle_trig_idx), (3.0, 0))

    def test_pattern_with_single_required_trigger_completes(self):
        """1つ目のトリガーだけを使うパターンは、エラー時もそこでサイクルを終える"""
        a = self.make()
        a.settings.data["patterns"]["p1"]["stages"].pop("t2")
        a._inspect_frames = fail_once(a._inspect_frames)
        self.assertEqual(self.run_loop(a, "t1", "t1"), ["ng", "ok"])
        self.assertEqual(a.commit_number, 3.0)

    def test_error_after_judgement_does_not_double_count(self):
        """サイクル完了後のエラーで、コミット番号や履歴を二重に進めない"""
        a = self.make()
        a._prune_qr_errors = fail_once(a._prune_qr_errors)
        self.run_loop(a, "t1", "t2", "t1", "t2")
        self.assertEqual((a.commit_number, a.cycle_trig_idx, a.cycle_active_pat_id), (3.0, 0, None))
        self.assertEqual(len(a.ng_history), 1)
        self.assertEqual(a.ng_history[0]["commit"], 1.0)

    def test_error_after_ng_keeps_single_history(self):
        a = self.make()
        a.settings.data["patterns"]["p1"]["stages"]["t1"] = {
            "conditions": {"cam_1": [{"class": "object", "count": "5"}]}}
        a._activate_ng_output.side_effect = fail_once(lambda *x: self.events.append("ng"))
        self.assertEqual(self.run_loop(a, "t1", "t2"), ["ng", "ok"])
        self.assertEqual(len(a.ng_history), 1)

    def test_pattern_error_keeps_delay_queue_aligned(self):
        """パターン判別に失敗しても、遅延適用のパターンが別のワークにずれない"""
        a = self.make(delay_cycles=1)
        sel = a.inputs["sel_s1"]
        original = a.get_current_pattern
        # 1台目=p1 / 2台目=判別エラー / 3台目=p2 / 4台目=p1。1サイクル遅れで適用される
        steps = iter([(True, original), (True, fail_once(original)), (False, original), (True, original)])

        def read():
            sel.is_active, func = next(steps)
            return func()
        a.get_current_pattern = read
        names = []
        a.v_pat_name.set.side_effect = names.append
        self.run_loop(a, *(["t1", "t2"] * 4))
        self.assertEqual(names[::2], ["SKIP", "J69", "パターン判別エラー", "左ドア"])
        self.assertEqual(self.events, ["skip", "skip", "ok", "ok", "ng", "ng", "ok", "ok"])
        self.assertEqual(a.commit_number, 5.0)

    def test_invalid_setting_does_not_stop_loop(self):
        """検査の前段（設定値の読取）でのエラーでもループは止まらない"""
        a = self.make()
        a.settings.data["inference"]["trigger_debounce_sec"] = "abc"
        self.assertEqual(self.run_loop(a, "t1", "t2"), ["ng", "ng"])
        self.assertEqual(a.commit_number, 2.0)

    def test_recording_error_has_no_ng_output(self):
        a = self.make(run_mode="recording")
        a._inspect_frames = fail_once(a._inspect_frames)
        self.assertEqual(self.run_loop(a, "t1", "t2"), [])
        self.assertEqual(a.ng_history, [])
        self.assertIn(mock.call("撮影処理エラー", COLOR_NG), a.update_status.call_args_list)
        self.assertEqual(a.commit_number, 2.0)

    def test_failure_inside_recovery_still_outputs_ng(self):
        """画面表示や記録も失敗する状況でも、NG出力と検査の継続は行う"""
        a = self.make()
        a._inspect_frames = fail_once(a._inspect_frames)
        a.append_to_csv = fail_once(a.append_to_csv)
        a.add_history = fail_once(a.add_history)
        self.assertEqual(self.run_loop(a, "t1", "t2"), ["ng", "ok"])
        self.assertFalse(a.inspecting)


if __name__ == "__main__":
    unittest.main()
