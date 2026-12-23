#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app.py - メインアプリケーション (InspectionSystem)
"""

import cv2
import threading
import time
import datetime
import logging
import queue
import os
import sys
import random
import csv
import tkinter as tk
from tkinter import messagebox
from PIL import Image, ImageTk
from pathlib import Path

from .constants import (
    RESULTS_DIR, RESULTS_SUBDIR_NG_RAW, COLOR_BG_MAIN, COLOR_BG_PANEL, COLOR_BG_INPUT,
    COLOR_TEXT_MAIN, COLOR_TEXT_SUB, COLOR_ACCENT, COLOR_OK, COLOR_NG, COLOR_WARNING,
    FONT_BOLD, FONT_LARGE, FONT_HUGE, FONT_NORMAL, FONT_FAMILY, VERSION,
    DELAYED_SKIP_PATTERN_ID, FILENAME_MIN_CONFIDENCE, INPUT_MODE_QR, INPUT_MODE_SIGNAL, QR_ERROR_PATTERN_PREFIX,
    COMMIT_MODE_OCR,
    JUDGE_ERR_INFERENCE, JUDGE_ERR_UNEXPECTED, JUDGE_ERR_NO_FRAME, JUDGE_ERR_NO_MODEL, JUDGE_ERRORS,
)
from .hardware import (
    DigitalInputDevice, OutputDevice, is_gpio_available, MockManager,
    QRCamera, resolve_camera_index,
)
from .qr_reader import QRReader, find_pattern_by_name
from . import commit_ocr
from .rec_counter import RecCounter, build_rows, expected_targets, rec_folder_name
from .settings import SettingsManager
from .widgets import create_card, Tooltip, HelpWindow, TenKeyDialog, get_commit_display_style, ask_door_start_side
from .dialogs import SettingsDialog

try:
    import pygame
    PYGAME_AVAILABLE = True
    # pygame.mixer.init() は起動時に行わず、初回使用時に遅延初期化する
except ImportError:
    PYGAME_AVAILABLE = False


def _ensure_mixer():
    """pygame.mixerを初回使用時に遅延初期化する (起動時間短縮)"""
    if PYGAME_AVAILABLE and not pygame.mixer.get_init():
        try:
            pygame.mixer.init()
        except Exception:
            pass

try:
    from ultralytics import YOLO
    from ultralytics.utils.plotting import Annotator, colors as yolo_colors
    YOLO_AVAILABLE = True
except ImportError:
    YOLO_AVAILABLE = False

try:
    from sahi import AutoDetectionModel
    from sahi.predict import get_sliced_prediction
    SAHI_AVAILABLE = True
except ImportError:
    SAHI_AVAILABLE = False


class InspectionSystem:
    # コミット番号の自動読取の状態（__init__ を通らないテスト用のアプリでも使えるよう既定値を置く）
    commit_known = True
    _last_commit_read = None
    _qr_disp = ("待機中", COLOR_TEXT_SUB)
    _commit_disp = None
    _commit_ocr_warned = False

    @property
    def delay_commit_queue(self):
        """遅延キュー（delay_pattern_queue）と同じ順番で、生産情報から読んだコミット番号を持つ"""
        q = self.__dict__.get("_delay_commit_queue")
        if q is None:
            q = self.__dict__["_delay_commit_queue"] = []
        return q

    def __init__(self):
        self.settings = SettingsManager()
        self.setup_dirs()
        self.setup_logging()

        self.commit_number = 1
        self.ng_history = []
        self.delay_pattern_queue = []
        self.commit_known = True          # コミット番号が確定しているか（自動読取で起動直後は False）
        self.elapsed_cycles = 0.0
        self.cycle_is_delayed_skip = False
        self.running = True
        self.camera_lock = threading.Lock()
        self.trigger_queue = queue.Queue()
        self.last_trigger_time = 0.0
        self.caps = {}
        self.last_frames = {}  # 各カメラの最新フレーム保持用 (設定画面のプレビュー等で使用)
        self.inputs = {}
        self.outputs = {}
        self.out_ok = None
        self.out_ng = None
        self.out_skip = None   # SKIP判定時出力
        self.out_busy = None   # 検査中（トリガー入力〜完了）出力
        self._output_lock = threading.Lock()
        self._ng_off_timer = None
        self._ng_buzzer_off_timer = None
        self._ok_off_timer = None
        self._skip_off_timer = None

        # サイクル管理用の状態変数
        self.cycle_active_pat_id = None  # 現在のサイクルで固定されたパターンID
        self.door_latch_pat_id = None    # ドアライン対応用：Fr時決定パターンの1台(Fr+Rr)保持用
        self.cycle_fired_trigs = set()   # 現在のサイクルで実行済みのトリガーID
        self.cycle_trig_idx = 0          # 現在待ち受けているトリガーのインデックス

        # 結果表示用の状態変数
        self.result_display_frames = {}   # {cam_id: tk_image} 判定結果の固定表示用
        self.result_display_until = 0     # 固定表示の終了時刻
        self.preview_paused = False       # 設定画面表示中などにプレビューを一時停止するフラグ
        self.inspecting = False           # 検査中フラグ（検査中はプレビュー停止）
        self.settings_open = False        # 設定画面表示中フラグ（設定画面が開いている間は検査を行わない）

        # QRコードによるパターン判別用
        self.qr_camera = None             # QR読取専用カメラ（QR方式のときだけ開く）
        self.qr_reader = QRReader()
        self.qr_errors = {}               # {内部ID: {"label", "detail", "frame"}} 未登録・カメラ異常の記録
        self._qr_error_seq = 0

        self.model = None
        self.sahi_model = None
        self.is_ncnn = False
        self._use_half = False  # CUDA有効時のみTrue（load_model()で設定）
        self.model_lock = threading.Lock()
        self.load_model()

        self.rec_counter = RecCounter()   # 撮影モードで集まった画像の枚数
        self._rec_place = "hidden"        # 撮影枚数の表示場所 (hidden / panel / preview)

        self.setup_hardware()
        self.setup_gui()

        # モックモードの場合、仮想GPIOパネルを表示 (Windows環境のみ)
        if self._is_simulation_mode():
            self.setup_mock_ui()
        
        # 起動時にコミット番号入力を表示 (少し遅らせて他のGUIが整うのを待つ)
        self.root.after(500, self.manual_commit_set_initial)
        # 起動30秒後から容量監視を開始（以降10分おきに自動実行）
        self.root.after(30 * 1000, self._monitor_storage)

    @staticmethod
    def _is_simulation_mode():
        """Windowsでの動作テスト（モックモード）かどうか。実機では模擬の検出結果を使わない"""
        return sys.platform == "win32" and not is_gpio_available()

    def setup_mock_ui(self):
        """モックモード時の仮想GPIO操作パネル (Windowsデバッグ用)"""
        try:
            if getattr(self, "mock_root", None) and self.mock_root.winfo_exists():
                self.mock_root.destroy()

            self.mock_root = tk.Toplevel(self.root)
            self.mock_root.title("仮想GPIOパネル")
            self.mock_root.geometry("400x780")
            self.mock_root.configure(bg=COLOR_BG_MAIN)
            self.mock_root.attributes("-topmost", True)
            self.mock_root.resizable(False, False)

            self.mock_container = tk.Frame(self.mock_root, bg=COLOR_BG_MAIN, padx=20, pady=20)
            self.mock_container.pack(fill=tk.BOTH, expand=True)

            self._build_mock_ui()
            self._update_mock_ui()
        except Exception as e:
            self.logger.error(f"仮想GPIOパネル初期化エラー: {e}")

    def refresh_mock_ui(self):
        """設定変更時などに仮想GPIOパネルの内容を再構築する"""
        try:
            if getattr(self, "mock_root", None) and self.mock_root.winfo_exists():
                if hasattr(self, "mock_container"):
                    for w in self.mock_container.winfo_children():
                        w.destroy()
                    self._build_mock_ui()
        except Exception as e:
            self.logger.error(f"仮想GPIOパネル更新再構築エラー: {e}")

    def _build_mock_ui(self):
        """仮想GPIOパネルのカード・ウィジェット群を構築"""
        container = self.mock_container

        # --- 入力 (トリガー) ---
        outer_t, inner_t = create_card(container, "仮想入力 (トリガー)")
        outer_t.pack(fill=tk.X, pady=(0, 15))

        for t in self.settings.data["gpio"]["triggers"]:
            btn = tk.Button(inner_t, text=f"{t['name']} (ピン {t['pin']})",
                            font=FONT_NORMAL, bg=COLOR_BG_INPUT, fg=COLOR_TEXT_MAIN,
                            activebackground=COLOR_ACCENT, activeforeground="black",
                            relief="flat", cursor="hand2",
                            command=lambda p=t['pin']: self._pulse_mock_input(p))
            btn.pack(fill=tk.X, pady=4)
            Tooltip(btn, "ボタンを押している間だけ入力がONになります")

        # NGリセット入力ボタン（設定されている場合）
        reset_pin = self.settings.data["gpio"].get("reset_pin")
        if reset_pin:
            try:
                r_num = int(str(reset_pin).strip())
                if r_num > 0:
                    btn_rst = tk.Button(inner_t, text=f"NGリセット入力 (ピン {r_num})",
                                        font=FONT_NORMAL, bg="#546E7A", fg="white",
                                        activebackground=COLOR_WARNING, activeforeground="black",
                                        relief="flat", cursor="hand2",
                                        command=lambda p=r_num: self._pulse_mock_input(p))
                    btn_rst.pack(fill=tk.X, pady=(4, 0))
                    Tooltip(btn_rst, "NG出力・ブザーを手動リセットします")
            except Exception:
                pass

        # --- 入力 (パターン決定ピン) ※信号入力方式のときだけ表示 ---
        self.mock_selectors = {}
        selector_pins = []
        if not self.is_qr_mode():
            outer_p, inner_p = create_card(container, "仮想入力 (パターン決定)")
            outer_p.pack(fill=tk.X, pady=(0, 15))
            selector_pins = self.settings.data["gpio"].get("pattern_pins", [])
        for s in selector_pins:
            f = tk.Frame(inner_p, bg=COLOR_BG_PANEL)
            f.pack(fill=tk.X, pady=2)
            
            var = tk.BooleanVar(value=MockManager.get_input_state(s['pin']))
            cb = tk.Checkbutton(f, text=f"{s['name']} (ピン {s['pin']})",
                                font=FONT_NORMAL, variable=var, 
                                bg=COLOR_BG_PANEL, fg=COLOR_TEXT_MAIN,
                                selectcolor=COLOR_BG_INPUT, activebackground=COLOR_BG_PANEL,
                                activeforeground=COLOR_TEXT_MAIN, relief="flat",
                                command=lambda p=s['pin'], v=var: MockManager.set_input(p, v.get()))
            cb.pack(side=tk.LEFT)
            self.mock_selectors[s['pin']] = var

        # --- 出力 (ステータス) ---
        outer_s, inner_s = create_card(container, "仮想出力 (ステータス)")
        outer_s.pack(fill=tk.X)

        self.mock_indicators = {}
        _outputs = self.settings.data["gpio"]["outputs"]
        _indicator_defs = [
            ("OK出力",    "ok",   COLOR_OK),
            ("NG出力",    "ng",   COLOR_NG),
            ("SKIP出力",  "skip", COLOR_WARNING),
            ("検査出力",  "busy", COLOR_ACCENT),
        ]
        for name, key, color in _indicator_defs:
            raw_pin = _outputs.get(key, "")
            pin_str = str(raw_pin).strip() if raw_pin is not None else ""
            label_text = f"{name} (ピン {pin_str})" if pin_str else f"{name} (仮想)"

            f = tk.Frame(inner_s, bg=COLOR_BG_PANEL)
            f.pack(fill=tk.X, pady=6)
            
            lbl = tk.Label(f, text=label_text, font=FONT_NORMAL, bg=COLOR_BG_PANEL, 
                           fg=COLOR_TEXT_MAIN, width=18, anchor="w")
            lbl.pack(side=tk.LEFT)
            
            # インジケータ (外枠と中身)
            outer_ind = tk.Frame(f, width=24, height=24, bg=COLOR_BG_INPUT, padx=2, pady=2)
            outer_ind.pack(side=tk.RIGHT)
            outer_ind.pack_propagate(False)

            ind = tk.Frame(outer_ind, bg="#444")
            ind.pack(fill=tk.BOTH, expand=True)

            watch_key = pin_str if pin_str else f"mock_{key}"
            self.mock_indicators[watch_key] = (ind, color)

        # 凡例・閉じる
        low_f = tk.Frame(container, bg=COLOR_BG_MAIN)
        low_f.pack(fill=tk.X, pady=(15, 0))
        tk.Label(low_f, text="※Windowsデバッグ専用機能です", 
                 font=(FONT_FAMILY, 9), bg=COLOR_BG_MAIN, fg=COLOR_TEXT_SUB).pack()

    def _pulse_mock_input(self, pin):
        """仮想入力を一瞬ONにする"""
        def _pulse():
            MockManager.set_input(pin, True)
            time.sleep(0.2)
            MockManager.set_input(pin, False)
        threading.Thread(target=_pulse, daemon=True).start()

    def _update_mock_ui(self):
        """出力状態を周期的に確認してUIを更新"""
        try:
            if not hasattr(self, "mock_indicators") or not hasattr(self, "mock_root"):
                return
            
            if not self.mock_root.winfo_exists():
                return
            
            # 出力状態の更新
            for pin, ind_data in self.mock_indicators.items():
                ind, color = ind_data
                state = MockManager.get_output_state(pin)
                ind.configure(bg=color if state else "#444")
            
            # セレクター状態の同期 (外部からの変更に対応する場合)
            if hasattr(self, "mock_selectors"):
                for pin, var in self.mock_selectors.items():
                    current = MockManager.get_input_state(pin)
                    if var.get() != current:
                        var.set(current)
            
            self.mock_root.after(100, self._update_mock_ui)
        except Exception as e:
            self.logger.error(f"仮想GPIOパネル更新エラー: {e}")

    def load_model(self):
        """設定されたパスからYOLOモデルをロードする (.pt / ncnn フォルダ両対応)"""
        # 読込に失敗したとき、以前のモデルで判定を続けないよう先に破棄する
        self.model = None
        self.sahi_model = None
        fallback = ("シミュレーションモードで動作します。" if self._is_simulation_mode()
                    else "判定が必要な検査はすべてNGになります。")
        if not YOLO_AVAILABLE:
            self.logger.warning(f"ultralytics がインストールされていません。{fallback}")
            return

        model_path = self.settings.data["inference"].get("model_path")
        if not model_path:
            self.logger.warning(f"モデルパスが設定されていません。{fallback}")
            return

        path_obj = Path(model_path)
        if not path_obj.exists():
            self.logger.warning(f"モデルファイルが見つかりません: {model_path}。{fallback}")
            return

        # NCNNモデルのフォルダ名要件チェック
        # Ultralyticsはフォルダ名の末尾が「.ncnn」であることでNCNNモデルと識別する
        # (*.ncnn/best.ncnn.param, *.ncnn/best.ncnn.bin が必要)
        if path_obj.is_dir() and not str(model_path).endswith(".ncnn"):
            self.logger.error(
                f"[NCNNフォルダ名エラー] 指定フォルダの名前が '.ncnn' で終わっていません。\n"
                f"  現在のパス: {model_path}\n"
                f"  Ultralyticsはフォルダ名が '*.ncnn' であることでNCNNモデルと識別します。\n"
                f"  一例: /home/pi/inspection_app/models/best.ncnn\n"
                f"  フォルダ内構成: best.ncnn/best.ncnn.param, best.ncnn/best.ncnn.bin"
            )
            return

        try:
            is_ncnn = path_obj.is_dir() or str(model_path).endswith(".ncnn")
            self.model = YOLO(model_path, task="detect") if is_ncnn else YOLO(model_path)
            self.is_ncnn = is_ncnn

            # CUDA が利用できない環境（Raspberry Pi 等）では half=True は無効にする
            try:
                import torch
                self._use_half = not is_ncnn and torch.cuda.is_available()
            except Exception:
                self._use_half = False

            fmt = "ncnn" if is_ncnn else "pt"
            # モデルのアーキテクチャ名を取得（YOLO8/11/26 等を判別してログ出力）
            arch_name = ""
            try:
                arch_name = getattr(self.model.model, "yaml", {}).get("yaml_file", "")
                if not arch_name:
                    arch_name = str(getattr(self.model, "model_name", "")) or ""
            except Exception:
                arch_name = ""
            arch_info = f" [{arch_name}]" if arch_name else ""
            self.logger.info(f"YOLOモデルをロードしました ({fmt}){arch_info}: {model_path}")

            # --- ウォームアップ推論 ---
            # YOLOは初回 predict() 時に内部グラフのJITコンパイルが走るため
            # 起動後すぐにバックグラウンドでダミー推論を行い、初回検査の遅延を解消する
            def _warmup(model=self.model):
                try:
                    import numpy as np
                    dummy = np.zeros((640, 640, 3), dtype=np.uint8)
                    with self.model_lock:
                        model.predict(dummy, verbose=False)
                    self.logger.info("YOLOモデルのウォームアップ完了")
                except Exception:
                    pass  # ウォームアップ失敗は無視（実際の推論には影響しない）
            threading.Thread(target=_warmup, daemon=True).start()

            # --- SAHIモデルの事前初期化 ---
            if bool(self.settings.data["inference"].get("sahi_enabled", False)) and SAHI_AVAILABLE:
                self._init_sahi_model()

        except Exception as e:
            self.logger.error(f"YOLOモデルのロードに失敗しました: {e}")

    def _init_sahi_model(self):
        """SAHIスライシング推論モデル (AutoDetectionModel) の初期化"""
        if not SAHI_AVAILABLE:
            self.logger.warning("sahiパッケージがインストールされていないため、SAHIは無効化されます。")
            self.sahi_model = None
            return None
        if self.model is None:
            self.sahi_model = None
            return None

        try:
            threshold = float(self.settings.data["inference"].get("threshold", 0.5))
            device = "cpu"
            try:
                import torch
                if torch.cuda.is_available():
                    device = "cuda:0"
            except Exception:
                pass

            self.sahi_model = AutoDetectionModel.from_pretrained(
                model_type="yolov8",
                model=self.model,
                confidence_threshold=threshold,
                device=device
            )
            self.logger.info(f"SAHIスライシング推論モデルを初期化しました (device={device})")
            return self.sahi_model
        except Exception as ex:
            self.logger.error(f"SAHIモデルの初期化に失敗しました: {ex}")
            self.sahi_model = None
            return None

    @staticmethod
    def _draw_sahi_boxes(frame, boxes_info, model_names=None):
        """
        SAHI検出ボックスをYOLOのplot()と同等のデザイン（Annotator）で描画する。
        boxes_info: [(x1, y1, x2, y2, cls_name, conf), ...]
        model_names: {cls_id: cls_name} の辞書（YOLOモデルのnames属性）
        """
        if not YOLO_AVAILABLE:
            # ultralytics 未インストール時のフォールバック描画
            img = frame.copy()
            for x1, y1, x2, y2, cls_name, conf in boxes_info:
                color = (79, 195, 247)
                cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
                label = f"{cls_name} {conf:.2f}"
                (w, h), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 1.0, 2)
                y_top = max(0, y1 - h - 6)
                cv2.rectangle(img, (x1, y_top), (x1 + w + 4, y1), color, -1)
                cv2.putText(img, label, (x1 + 2, y1 - 4),
                            cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2, cv2.LINE_AA)
            return img

        # クラス名→ID の逆引きマップ（YOLOカラーパレットとクラス色を合わせる）
        name_to_id = {}
        if model_names:
            name_to_id = {v: k for k, v in model_names.items()}

        annotator = Annotator(frame.copy(), line_width=None, font_size=None)
        for x1, y1, x2, y2, cls_name, conf in boxes_info:
            cls_id = name_to_id.get(cls_name, hash(cls_name) % 80)
            color = yolo_colors(cls_id, bgr=True)
            annotator.box_label([x1, y1, x2, y2], f"{cls_name} {conf:.2f}", color=color)
        return annotator.result()

    def get_results_dir(self):
        """設定から結果保存ディレクトリを取得する"""
        path_str = self.settings.data["storage"].get("results_dir", str(RESULTS_DIR))
        return Path(path_str)

    # ------------------------------------------------------------------
    # 初期設定
    # ------------------------------------------------------------------
    def setup_dirs(self):
        try:
            res_dir = self.get_results_dir()
            # 大元のディレクトリを確実に作成する
            res_dir.mkdir(parents=True, exist_ok=True)
            for d in ["OK", "NG", "SKIP", "REC"]:
                (res_dir / "images" / d).mkdir(parents=True, exist_ok=True)
            (res_dir / "logs").mkdir(parents=True, exist_ok=True)
            (res_dir / "csv").mkdir(parents=True, exist_ok=True)
            print(f"ディレクトリ構成を確認しました: {res_dir}")
        except Exception as e:
            # GUI起動前なのでprintも使用
            msg = f"ディレクトリ生成エラー: {e}\n現在の結果出力先: {self.get_results_dir()}"
            print(msg)
            if hasattr(self, 'logger'):
                self.logger.error(msg)

    def setup_logging(self):
        res_dir = self.get_results_dir()
        log_f = res_dir / "logs" / f"app_{datetime.datetime.now().strftime('%Y%m%d')}.log"
        # 既存のハンドラをクリアして再設定可能にする
        for handler in logging.root.handlers[:]:
            logging.root.removeHandler(handler)
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(message)s',
            handlers=[
                logging.FileHandler(log_f, encoding='utf-8'),
                logging.StreamHandler()
            ]
        )
        self.logger = logging.getLogger(__name__)

    def setup_hardware(self):
        # [P-4] caps 差し替え中にプレビューループが競合しないよう一時停止する
        prev_paused = getattr(self, 'preview_paused', False)
        self.preview_paused = True
        try:
            self._cancel_all_output_timers()
            if hasattr(self, 'inputs'):
                for d in self.inputs.values():
                    d.close()
            if hasattr(self, 'outputs'):
                for d in self.outputs.values():
                    d.close()
            for c in self.caps.values():
                c.release()
            self._close_qr_camera()

            self.inputs = {}
            self.outputs = {}
            self.caps = {}
            data = self.settings.data

            for t in data["gpio"]["triggers"]:
                dev = DigitalInputDevice(t["pin"], pull_up=True, bounce_time=0.05)
                dev.when_activated = lambda i=t["id"]: self.trigger_queue.put(i)
                self.inputs[t["id"]] = dev

            # QR方式ではパターン切替ピンを使わない（他の用途に割り当てられている可能性があるため開かない）
            if not self.is_qr_mode():
                for s in data["gpio"].get("pattern_pins", []):
                    self.inputs[f"sel_{s['id']}"] = DigitalInputDevice(s["pin"], pull_up=True, bounce_time=0.05)

            reset_pin = data["gpio"].get("reset_pin")
            if reset_pin:
                try:
                    pin_num = int(reset_pin)
                    if pin_num > 0:
                        dev_reset = DigitalInputDevice(pin_num, pull_up=True, bounce_time=0.05)
                        dev_reset.when_activated = self.stop_buzzer
                        self.inputs["reset"] = dev_reset
                        self.logger.info(f"NGリセット入力ピン初期化: BCM {pin_num}")
                except Exception as e:
                    self.logger.error(f"NGリセット入力ピン初期化失敗: {e}")

            def _init_out(key):
                raw = data["gpio"]["outputs"].get(key, "")
                raw_str = str(raw).strip() if raw is not None else ""
                if raw_str != "":
                    try:
                        pin_num = int(raw_str)
                        dev = OutputDevice(pin_num)
                        self.outputs[key] = dev
                        return dev
                    except Exception as ex:
                        self.logger.warning(f"{key}出力ピン初期化失敗 (pin={raw_str}): {ex}")
                # Windows等のモック環境でピン未設定の場合、仮想モックデバイスを作成してUI点灯テストを可能にする
                if not is_gpio_available():
                    mock_dev = OutputDevice(f"mock_{key}")
                    self.outputs[key] = mock_dev
                    return mock_dev
                return None

            self.out_ok = _init_out("ok")
            self.out_ng = _init_out("ng")
            self.out_skip = _init_out("skip")
            self.out_busy = _init_out("busy")

            # Linux環境でのカメラ by_path 自動マイグレーション（未設定の場合に物理USBポートを自動記憶）
            if sys.platform.startswith("linux"):
                by_path_dir = "/dev/v4l/by-path"
                if os.path.exists(by_path_dir):
                    by_path_map = {}
                    try:
                        for fname in sorted(os.listdir(by_path_dir)):
                            full_p = os.path.join(by_path_dir, fname)
                            real_p = os.path.realpath(full_p)
                            if "index0" in fname or real_p not in by_path_map:
                                by_path_map[real_p] = full_p
                    except Exception:
                        pass
                    
                    migrated = False
                    for c in data["cameras"]:
                        if not c.get("by_path"):
                            c_idx = c.get("index", 0)
                            dev_node = f"/dev/video{c_idx}"
                            if dev_node in by_path_map:
                                c["by_path"] = by_path_map[dev_node]
                                migrated = True
                                self.logger.info(f"カメラ '{c.get('name')}' の物理USBポート(by_path)を自動登録しました: {c['by_path']}")
                    if migrated:
                        self.settings.save_settings()

            cap_res = data["storage"]["capture_res"]

            def _open_camera(c, cap_res):
                """カメラを並列で開く (起動時間短縮 & 物理USBポート永続固定)"""
                try:
                    target_idx = resolve_camera_index(c)
                    backend = cv2.CAP_V4L2 if sys.platform.startswith('linux') else cv2.CAP_ANY
                    cap = cv2.VideoCapture(target_idx, backend)
                    if cap and cap.isOpened():
                        w, h = map(int, cap_res.split('x'))
                        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
                        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
                        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
                        with self.camera_lock:
                            self.caps[c["id"]] = cap
                        self.logger.info(f"カメラ(インデックス {target_idx}, ポート固定: {c.get('by_path', 'なし')})を初期化しました: {c['name']}")
                    else:
                        self.logger.error(f"カメラ(インデックス {target_idx})を開けませんでした: {c['name']}")
                except Exception as e:
                    self.logger.error(f"カメラ初期化エラー ({c['name']}): {e}")

            # 複数カメラを並列オープン
            cam_threads = [threading.Thread(target=_open_camera, args=(c, cap_res), daemon=True)
                           for c in data["cameras"]]
            if self.is_qr_mode():
                cam_threads.append(threading.Thread(target=self._open_qr_camera, daemon=True))
            for t in cam_threads:
                t.start()
            for t in cam_threads:
                t.join(timeout=5.0)  # 最大5秒待機
        except Exception as e:
            self.logger.error(f"ハードウェアエラー: {e}")
        finally:
            # ハードウェア再初期化完了後、プレビューを元の状態に戻す
            self.preview_paused = prev_paused

    def get_current_pattern(self):
        st = []
        for s in self.settings.data["gpio"].get("pattern_pins", []):
            pin_id = f"sel_{s['id']}"
            if pin_id in self.inputs:
                st.append(1 if self.inputs[pin_id].is_active else 0)
            else:
                st.append(0)
        for pid in self.settings.data["pattern_order"]:
            p = self.settings.data["patterns"][pid]
            if p.get("pin_condition") == st:
                return pid
        return None

    # ------------------------------------------------------------------
    # QRコードによるパターン判別
    # ------------------------------------------------------------------
    def is_qr_mode(self):
        """仕様入力方式がQRコードかどうか"""
        return self.settings.data.get("pattern_input", {}).get("mode", INPUT_MODE_SIGNAL) == INPUT_MODE_QR

    def _open_qr_camera(self):
        cfg = self.settings.data["pattern_input"]
        try:
            cam = QRCamera(cfg.get("camera", {}), cfg.get("capture_res", "1280x720"))
            if cam.open():
                self.qr_camera = cam
                self.logger.info(f"QR読取カメラ(インデックス {cam.index})を初期化しました")
            else:
                self.logger.error(f"QR読取カメラ(インデックス {cam.index})を開けませんでした")
        except Exception as e:
            self.logger.error(f"QR読取カメラ初期化エラー: {e}")

    def _close_qr_camera(self):
        cam = getattr(self, "qr_camera", None)
        self.qr_camera = None
        if cam is not None:
            cam.close()

    def is_commit_ocr_mode(self):
        """QR方式で、コミット番号を文字認識で読み取る設定か（OCRが使えない環境ではトリガーで歩進する）"""
        if not self.is_qr_mode():
            return False
        cfg = self.settings.data.get("pattern_input", {}).get("commit", {})
        if cfg.get("mode") != COMMIT_MODE_OCR:
            return False
        ok, reason = commit_ocr.check_available(cfg.get("lang", "eng"), cfg.get("tessdata_dir", ""))
        if not ok and not self._commit_ocr_warned:
            self._commit_ocr_warned = True
            self.logger.warning(f"コミット番号の文字認識を使えないため、トリガーで歩進する方式で動作します: {reason}")
            try:
                self.root.after(0, lambda: messagebox.showwarning(
                    "コミット番号の自動読取",
                    f"コミット番号の文字認識を使えないため、従来どおりトリガーで歩進する方式（1サイクルで＋1）で動作します。\n\n{reason}\n\n"
                    + commit_ocr.INSTALL_HINT, parent=self.root))
            except Exception:
                pass
        return ok

    def take_commit_read(self):
        """直近のパターン判別で読んだコミット番号を取り出す（遅延キューに積む用）"""
        value, self._last_commit_read = self._last_commit_read, None
        return value

    def resolve_current_pattern(self):
        """
        設定中の仕様入力方式で現在のパターンを判別する。
        戻り値: パターンID / None（該当なし・QRなし = SKIP） / QRエラーの内部ID（NG）

        判別中に想定外のエラーが起きた場合もQRエラーと同じ扱いにする。
        遅延キューに必ず1件積むことで、以降のワークとパターンの対応がずれないようにする。
        """
        self._last_commit_read = None
        try:
            return self._resolve_pattern_by_input()
        except Exception:
            self.logger.exception("パターン判別中に想定外のエラーが発生しました")
            return self._register_qr_error("パターン判別エラー", "パターン判別エラー", None)

    def _resolve_pattern_by_input(self):
        if not self.is_qr_mode():
            return self.get_current_pattern()

        text, frame, camera_ok = self._read_qr_text()
        if text and self.is_commit_ocr_mode():
            # QRと同じ生産情報のコミット番号を読む（QRの制限時間内で取り直す）
            self._last_commit_read = self._read_commit_label(frame, getattr(self, "_qr_deadline", None))
        if not camera_ok:
            self.logger.error("QR読取カメラから映像を取得できません")
            self._show_qr_result("カメラ異常", COLOR_NG)
            return self._register_qr_error("QRカメラ異常", "QRカメラ異常", None)
        if not text:
            # QRが無い対象もあるため、エラーにせずSKIPとする
            self.logger.info("QRコードなし（SKIP扱い）")
            self._show_qr_result("なし", COLOR_TEXT_SUB)
            return None

        pid = find_pattern_by_name(self.settings.data, text)
        if pid is None:
            self.logger.warning(f"未登録のQRコードを読み取りました: {text}")
            self._show_qr_result(f"未登録 {text}", COLOR_NG)
            return self._register_qr_error("QR未登録", f"QR未登録: {text}", frame)

        self.logger.info(f"QRコード読取: {text}")
        self._show_qr_result(text, COLOR_OK)
        return pid

    def _read_qr_text(self):
        """
        制限時間内で、新しい画像を取り直しながらQRを読む。
        戻り値: (読取文字列 or None, 読み取った画像, カメラから映像を取得できたか)
        """
        cfg = self.settings.data["pattern_input"]
        cam = self.qr_camera
        if cam is None:
            return None, None, False

        roi = cfg.get("roi")
        deadline = time.monotonic() + float(cfg.get("read_timeout_sec", 1.0))
        self._qr_deadline = deadline
        got_frame = False
        try:
            while True:
                frame = cam.read(discard_stale=not got_frame)
                if frame is not None:
                    got_frame = True
                    text, _ = self.qr_reader.read_qr(frame, roi, deadline)
                    if text:
                        return text, frame, True
                else:
                    time.sleep(0.02)
                if time.monotonic() >= deadline:
                    return None, None, got_frame
        except Exception as e:
            self.logger.error(f"QR読取エラー: {e}")
            return None, None, False

    def _read_commit_label(self, frame, deadline):
        """
        QRを読めた画像からコミット番号をOCRする。読めなければ、QRの制限時間内で画像を取り直す。
        少なくとも最初の画像では必ず試す。戻り値: 番号(int) or None
        """
        cfg = self.settings.data["pattern_input"].get("commit", {})
        roi, lang, tdir = cfg.get("roi"), cfg.get("lang", "eng"), cfg.get("tessdata_dir", "")
        tries = 0
        while frame is not None:
            tries += 1
            value, conf, raw, err = commit_ocr.read_commit(frame, roi, lang, tdir)
            if value is not None:
                self.logger.info(f"コミット番号読取: {value:04d}（信頼度 {conf:.1f}% / 生文字 '{raw}' / {tries}回目）")
                return value
            if err:
                self.logger.error(f"コミット番号読取エラー: {err}")
                return None
            if deadline is None or time.monotonic() >= deadline or self.qr_camera is None:
                break
            try:
                frame = self.qr_camera.read(discard_stale=True)
            except Exception as e:
                self.logger.error(f"コミット番号読取のカメラエラー: {e}")
                break
        self.logger.warning(f"コミット番号を読み取れませんでした（{tries}回）")
        return None

    def apply_commit_read(self, value, label="Fr"):
        """
        サイクルの最初に、生産情報から読んだ番号でコミット番号を決める（文字認識で読み取るときだけ）。
        読めた → その番号。前の番号+1と違えば警告する。読めない → 歩進した番号のまま（推定）。
        ドアラインでは Fr のサイクルでだけ呼ぶ（Rr は Fr と同じ番号）。
        """
        if not self.is_commit_ocr_mode():
            return
        expected = int(self.commit_number)
        frac = self.commit_number - int(self.commit_number)
        if value is None:
            if self.commit_known:
                self.logger.warning(f"コミット読取失敗（推定 {expected:04d} で続行）")
                self._set_commit_disp(f"推定 {expected:04d}（読取失敗）", COLOR_WARNING)
            else:
                self.logger.warning("コミット読取失敗（番号が未確定のため 0000 で記録）")
                self._set_commit_disp("読取失敗（番号未確定）", COLOR_WARNING)
            return
        if self.commit_known and value != expected:
            self.logger.warning(f"コミット番号が飛びました（予想 {expected:04d} → 読取 {value:04d}）")
            self._set_commit_disp(f"飛び {expected:04d}→{value:04d}", COLOR_WARNING)
        else:
            self._set_commit_disp(f"読取 {value:04d}", COLOR_OK)
        self.commit_number = float(value) + frac
        self.commit_known = True
        self.root.after(0, lambda: self.v_commit.set(self.get_commit_str(for_ui=True)))

    def _set_commit_disp(self, text, color):
        self._commit_disp = (text, color)
        self._refresh_input_mode_label()

    def _register_qr_error(self, label, detail, frame):
        """
        QRエラーを記録し、内部IDを返す。
        遅延キューを通っても該当車と対応するよう、読取内容と画像はIDに紐付けておく。
        """
        self._qr_error_seq += 1
        err_id = f"{QR_ERROR_PATTERN_PREFIX}{self._qr_error_seq}"
        self.qr_errors[err_id] = {"label": label, "detail": detail, "frame": frame}

        # 遅延適用時はNG出力が後のサイクルになるため、読取時点ではブザーと画面表示だけで知らせる
        d = self.settings.data
        if (float(d.get("system", {}).get("delay_cycles", 0)) > 0
                and d["inference"].get("mode", "inspection") == "inspection"):
            self._play_ng_buzzer(d["inference"])
        return err_id

    def _get_qr_error(self, pat_id):
        """内部IDに対応するQRエラーを返す。QRエラーでなければ None"""
        if not isinstance(pat_id, str) or not pat_id.startswith(QR_ERROR_PATTERN_PREFIX):
            return None
        return self.qr_errors.get(pat_id) or {"label": "QR未登録", "detail": "QR未登録", "frame": None}

    def _prune_qr_errors(self):
        """今後使われないQRエラーの記録（画像）を破棄する"""
        in_use = set(self.delay_pattern_queue) | {self.cycle_active_pat_id, self.door_latch_pat_id}
        for err_id in [k for k in self.qr_errors if k not in in_use]:
            self.qr_errors.pop(err_id, None)

    def _save_unregistered_qr_image(self, qr_error, trig_name, commit_str):
        """
        未登録QRの画像を保存する。NG履歴の検索条件 (NG_*_コミット番号_*) に合う名前で
        NGフォルダに置くため、履歴のダブルクリックで検査画像と一緒に表示される。
        """
        frame = qr_error.get("frame")
        if frame is None:
            return
        name = f"NG_{qr_error['label']}_QRカメラ_{trig_name}_{commit_str}_0.00.jpg"
        name = "".join(c for c in name if c not in '<>:"/\\|?*')
        path = self.get_results_dir() / "images" / "NG" / name

        def _write():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).save(path, quality=95)
                self.logger.info(f"保存成功: {name}")
            except Exception as e:
                self.logger.error(f"未登録QR画像の保存失敗: {e}")
        threading.Thread(target=_write, daemon=True).start()

    def _show_qr_result(self, text, color):
        """操作パネルに直近のQR読取結果を表示する（検査スレッドから呼ばれる）"""
        self._qr_disp = (text, color)
        self._refresh_input_mode_label()

    def _refresh_input_mode_label(self):
        """QRの読取結果と、自動読取のときはコミット番号の読取結果を1行で表示する"""
        text, color = self._qr_disp
        text = f"QR: {text}"
        if self._commit_disp is not None:
            ctext, ccolor = self._commit_disp
            text += f" / コミット: {ctext}"
            if color == COLOR_OK and ccolor != COLOR_OK:
                color = ccolor
        self.root.after(0, lambda: self.lbl_input_mode.config(text=text, fg=color))

    def update_input_mode_ui(self):
        """操作パネルの仕様入力方式の表示を初期状態にする"""
        if self.is_qr_mode():
            text = "QR: 待機中"
            if self.is_commit_ocr_mode():
                text += " / コミット: 文字認識で読取"
        else:
            text = "仕様入力: 信号"
        self.lbl_input_mode.config(text=text, fg=COLOR_TEXT_SUB)

    # ------------------------------------------------------------------
    # GUI
    # ------------------------------------------------------------------
    def setup_gui(self):
        self.root = tk.Tk()
        self.root.title(f"自動検査システム {VERSION}")
        self.root.geometry("1400x900")
        self.root.configure(bg=COLOR_BG_MAIN)
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

        # ウィンドウ最大化（Windows/Raspi(X11)/Wayland対応）
        self.root.update_idletasks()
        try:
            self.root.state("zoomed")          # Windows向け
        except tk.TclError:
            try:
                # ラズパイ(X11)向け: タスクバーを隠さずに最大化
                self.root.attributes('-zoomed', True)
            except tk.TclError:
                # Wayland (Bookworm等) またはその他のフォールバック
                # 画面サイズを取得してジオメトリに設定
                w = self.root.winfo_screenwidth()
                h = self.root.winfo_screenheight()
                self.root.geometry(f"{w}x{h}+0+0")

        # --- ヘッダー ---
        self.header = tk.Frame(self.root, bg=COLOR_BG_PANEL, height=80)
        self.header.pack(fill=tk.X)

        self.lbl_status = tk.Label(self.header, text="システム待機中", font=FONT_LARGE,
                                   bg=COLOR_BG_PANEL, fg=COLOR_ACCENT)
        self.lbl_status.pack(side=tk.LEFT, padx=30, pady=15)

        self.lbl_clock = tk.Label(self.header, text="", font=FONT_LARGE,
                                  bg=COLOR_BG_PANEL, fg=COLOR_TEXT_MAIN)
        self.lbl_clock.pack(side=tk.RIGHT, padx=30)
        self.update_clock()

        btn_help = tk.Button(self.header, text="？", font=FONT_BOLD,
                             bg=COLOR_BG_INPUT, fg=COLOR_ACCENT,
                             relief="flat", width=3,
                             command=self.show_main_help)
        btn_help.pack(side=tk.RIGHT, padx=10)
        Tooltip(btn_help, "操作方法を表示します")

        # --- モード切り替えボタン ---
        mode_frm = tk.Frame(self.header, bg=COLOR_BG_PANEL)
        mode_frm.pack(side=tk.RIGHT, padx=20)

        self.v_mode = tk.StringVar(
            value=self.settings.data["inference"].get("mode", "inspection"))

        def _set_mode(m):
            self.v_mode.set(m)
            self.settings.data["inference"]["mode"] = m
            self.settings.save_settings()
            self.update_mode_ui()
            self.update_rec_count_ui()

        self.btn_insp = tk.Button(mode_frm, text="検査モード", font=FONT_BOLD,
                                  width=12, relief="flat",
                                  command=lambda: _set_mode("inspection"))
        self.btn_insp.pack(side=tk.LEFT, padx=5)

        self.btn_rec = tk.Button(mode_frm, text="撮影モード", font=FONT_BOLD,
                                 width=12, relief="flat",
                                 command=lambda: _set_mode("recording"))
        self.btn_rec.pack(side=tk.LEFT, padx=5)

        self.update_mode_ui()

        # --- メインコンテンツ ---
        main = tk.Frame(self.root, bg=COLOR_BG_MAIN)
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # カメラプレビュー
        # pack_propagate(False) により、プレビュー画像のサイズに引っ張られてカメラエリアが膨張するのを抑止する
        self.v_frm_outer, v_frm_inner = create_card(main, "カメラプレビュー")
        self.v_frm_outer.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.v_frm_outer.pack_propagate(False)
        self.cam_labels = {}

        self.v_frm = tk.Frame(v_frm_inner, bg=COLOR_BG_PANEL)
        self.v_frm.pack(fill=tk.BOTH, expand=True)

        cams = self.settings.data["cameras"]
        rows = 2 if len(cams) > 2 else 1
        cols = 2 if len(cams) >= 2 else 1

        for i, c in enumerate(cams):
            # カメラ名を取得。空白のみの場合はカメラIDをフォールバックとして使用する
            cam_display_name = (c.get("name", "") or "").strip() or str(c["id"])
            f = tk.LabelFrame(self.v_frm, text=cam_display_name, font=FONT_BOLD,
                              bg=COLOR_BG_PANEL, fg=COLOR_TEXT_MAIN, bd=1, relief="solid")
            f.grid(row=i // cols, column=i % cols, sticky="nsew", padx=5, pady=5)
            l = tk.Label(f, bg="black")
            l.pack(fill=tk.BOTH, expand=True)
            self.cam_labels[c["id"]] = l

        for i in range(rows):
            self.v_frm.rowconfigure(i, weight=1)
        for i in range(cols):
            self.v_frm.columnconfigure(i, weight=1)

        # 操作パネル
        pnl_outer, pnl = create_card(main, "操作パネル")
        pnl_outer.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        pnl_outer.config(width=420)
        pnl_outer.pack_propagate(False)

        tk.Label(pnl, text="コミット番号", font=FONT_BOLD,
                 bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB).pack(pady=(5, 2))
        cf = tk.Frame(pnl, bg=COLOR_BG_PANEL)
        cf.pack(fill=tk.X, padx=10, pady=5)
        tk.Button(cf, text="－", font=FONT_LARGE, bg=COLOR_BG_INPUT,
                  fg=COLOR_TEXT_MAIN, width=3, relief="flat",
                  command=lambda: self.adjust_commit(-1)).pack(side=tk.LEFT, fill=tk.Y)
        tk.Button(cf, text="＋", font=FONT_LARGE, bg=COLOR_BG_INPUT,
                  fg=COLOR_TEXT_MAIN, width=3, relief="flat",
                  command=lambda: self.adjust_commit(1)).pack(side=tk.RIGHT, fill=tk.Y)
        self.v_commit = tk.StringVar(value="0001")
        self.lbl_commit = tk.Label(cf, textvariable=self.v_commit,
                                   bg=COLOR_BG_INPUT, fg=COLOR_ACCENT)
        self.update_commit_display()
        self.lbl_commit.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=6)
        tk.Button(pnl, text="番号入力", font=FONT_NORMAL, bg="#546E7A",
                  fg="white", relief="flat",
                  command=self.manual_commit_set).pack(fill=tk.X, padx=10, pady=5)

        tk.Label(pnl, text="現在パターン", font=FONT_BOLD,
                 bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB).pack(pady=(10, 2))
        self.v_pat_name = tk.StringVar(value="---")

        pat_frm = tk.Frame(pnl, bg=COLOR_BG_PANEL)
        pat_frm.pack(fill=tk.X, padx=10)
        tk.Label(pat_frm, textvariable=self.v_pat_name, font=FONT_LARGE,
                 bg=COLOR_BG_INPUT, fg=COLOR_ACCENT, pady=5).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_queue = tk.Button(pat_frm, text="以降一覧", font=FONT_NORMAL, bg="#546E7A",
                                   fg="white", relief="flat", command=self.show_queue_list)
        self.btn_queue.pack(side=tk.LEFT, padx=(5, 0), fill=tk.Y)
        Tooltip(self.btn_queue, "遅延適用される待機中のパターン一覧を表示します")

        # 仕様入力方式と、直近のQR読取結果（切替は詳細設定のシステムタブで行う）
        self.lbl_input_mode = tk.Label(pnl, text="", font=FONT_NORMAL, anchor="w", justify=tk.LEFT,
                                       wraplength=370, bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB)
        self.lbl_input_mode.pack(fill=tk.X, padx=10, pady=(4, 0))
        self.update_input_mode_ui()

        # --- 操作ボタンエリア（下端に積み上げ配置） ---
        bottom_frm = tk.Frame(pnl, bg=COLOR_BG_PANEL)
        bottom_frm.pack(side=tk.BOTTOM, fill=tk.X, pady=(5, 5))

        # 詳細設定
        btn_settings = tk.Button(bottom_frm, text="詳細設定", font=FONT_BOLD, bg="#455A64",
                                 fg="white", height=2, relief="flat", command=self.open_settings)
        btn_settings.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=5)

        # ブザー停止
        btn_buzzer = tk.Button(bottom_frm, text="ブザー停止", font=FONT_BOLD, bg=COLOR_NG,
                               fg="white", height=2, relief="flat", command=self.stop_buzzer)
        btn_buzzer.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(10, 5))

        # 履歴リセット・結果フォルダ
        hist_btn_frm = tk.Frame(bottom_frm, bg=COLOR_BG_PANEL)
        hist_btn_frm.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=5)
        tk.Button(hist_btn_frm, text="履歴リセット", font=FONT_NORMAL, bg="#546E7A",
                  fg="white", relief="flat", command=self.clear_history).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(hist_btn_frm, text="結果フォルダ", font=FONT_NORMAL, bg="#546E7A",
                  fg="white", relief="flat", command=self.open_results_folder).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

        # --- NG履歴エリア（残りスペースを可変長で埋める） ---
        self.lbl_history_title = tk.Label(pnl, text="NG履歴 (ダブルクリックで確認)", font=FONT_BOLD,
                                          bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB)
        self.lbl_history_title.pack(side=tk.TOP, pady=(10, 2))

        h_frm = tk.Frame(pnl, bg=COLOR_BG_PANEL)
        h_frm.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=(0, 5))
        self.history_frm = h_frm

        self.lb_history = tk.Listbox(h_frm, font=(FONT_FAMILY, 14),
                                     bg=COLOR_BG_INPUT, fg=COLOR_TEXT_MAIN,
                                     selectbackground=COLOR_ACCENT,
                                     selectforeground="black", relief="flat")
        self.lb_history.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.lb_history.bind("<Double-Button-1>", self.on_history_double_click)
        self.lb_history.bind("<Return>", self.on_history_double_click)

        sb = tk.Scrollbar(h_frm, orient=tk.VERTICAL, command=self.lb_history.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.lb_history.config(yscrollcommand=sb.set)

        # --- 撮影枚数エリア（撮影モード中だけ表示。場所は _place_rec_count で決める） ---
        self.rec_frm = tk.Frame(main, bg=COLOR_BG_PANEL)
        self.lbl_rec_title = tk.Label(self.rec_frm, text="撮影枚数 (集計中)", font=FONT_BOLD,
                                      bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB)
        self.lbl_rec_title.pack(side=tk.TOP, pady=(0, 2))
        # 幅は配置場所に合わせて広げ、長い名称は折り返す
        self.txt_rec_count = tk.Text(self.rec_frm, font=FONT_NORMAL, width=1, height=1, wrap=tk.CHAR,
                                     bg=COLOR_BG_INPUT, fg=COLOR_TEXT_MAIN, relief="flat",
                                     padx=4, pady=4, cursor="arrow", takefocus=0,
                                     tabs=(66, "right", 74, "left"), state=tk.DISABLED)
        self.txt_rec_count.tag_configure("row", lmargin2=74, spacing3=4)
        self.txt_rec_count.tag_configure("count", foreground=COLOR_ACCENT)
        self.txt_rec_count.tag_configure("zero", foreground=COLOR_WARNING)
        self.txt_rec_count.tag_configure("sub", foreground=COLOR_TEXT_SUB)
        sb_rec = tk.Scrollbar(self.rec_frm, orient=tk.VERTICAL, command=self.txt_rec_count.yview)
        sb_rec.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt_rec_count.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.txt_rec_count.config(yscrollcommand=sb_rec.set)
        self._pnl, self._pnl_bottom = pnl, bottom_frm
        # 画面サイズの変更後、パネル内の配置が確定してから表示場所を決める
        pnl.bind("<Configure>", lambda e: self.root.after(50, self._place_rec_count))
        self.update_rec_count_ui()

        # アプリインスタンスの保持とループ開始
        self.root.app_instance = self
        threading.Thread(target=self._preview_loop, daemon=True).start()
        threading.Thread(target=self._main_logic_loop, daemon=True).start()


    def show_queue_list(self):
        """遅延キューに蓄積されているパターン一覧をダイアログで表示する"""
        d = self.settings.data
        patterns = d.get("patterns", {})
        queue = list(self.delay_pattern_queue)
        delay_cycles = float(d.get("system", {}).get("delay_cycles", 0))

        win = tk.Toplevel(self.root)
        win.title("遅延パターン一覧")
        win.configure(bg=COLOR_BG_MAIN)
        win.transient(self.root)
        win.geometry("480x420")
        win.resizable(True, True)

        # ヘッダー
        hdr = tk.Frame(win, bg=COLOR_BG_PANEL, pady=10)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="遅延キュー　待機パターン一覧", font=FONT_BOLD,
                 bg=COLOR_BG_PANEL, fg=COLOR_ACCENT).pack(padx=20, anchor="w")
        tk.Label(hdr, text=f"遅延サイクル数: {delay_cycles}　キュー長: {len(queue)}",
                 font=FONT_NORMAL, bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB).pack(padx=20, anchor="w")

        # リスト
        body = tk.Frame(win, bg=COLOR_BG_MAIN, padx=15, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        lb_frm = tk.Frame(body, bg=COLOR_BG_MAIN)
        lb_frm.pack(fill=tk.BOTH, expand=True)

        lb = tk.Listbox(lb_frm, font=(FONT_FAMILY, 14),
                        bg=COLOR_BG_INPUT, fg=COLOR_TEXT_MAIN,
                        selectbackground=COLOR_ACCENT, selectforeground="black",
                        relief="flat")
        lb.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = tk.Scrollbar(lb_frm, orient=tk.VERTICAL, command=lb.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        lb.config(yscrollcommand=sb.set)

        if not queue:
            lb.insert(tk.END, "（待機中のパターンはありません）")
        else:
            for i, pid in enumerate(queue):
                pat = patterns.get(pid)
                if pid is None:
                    pat_name = "（未確定 / SKIP）"
                elif self._get_qr_error(pid):
                    pat_name = f"（{self._get_qr_error(pid)['detail']}）"
                elif pat:
                    pat_name = pat.get("name", pid)
                else:
                    pat_name = f"（不明: {pid}）"
                lb.insert(tk.END, f"  {i + 1}. {pat_name}")

        # 閉じるボタン
        tk.Button(win, text="閉じる", font=FONT_BOLD, bg=COLOR_BG_INPUT,
                  fg=COLOR_TEXT_MAIN, relief="flat", pady=8,
                  command=win.destroy).pack(fill=tk.X, padx=15, pady=(0, 12))

    def on_closing(self):
        """アプリケーション終了時のリソース解放と安全なシャットダウン"""
        if messagebox.askokcancel("終了", "アプリケーションを終了しますか？"):
            self.running = False
            self.logger.info("シャットダウン処理を開始します...")

            # 仮想GPIOモックの終了 (使用時)
            if hasattr(self, "mock_root") and self.mock_root.winfo_exists():
                try:
                    self.mock_root.destroy()
                except Exception: pass

            # 出力タイマーのクリーンアップ
            self._cancel_all_output_timers()

            # GPIOリソースの解放
            try:
                for d in getattr(self, 'inputs', {}).values():
                    if hasattr(d, 'close'): d.close()
                for d in getattr(self, 'outputs', {}).values():
                    if hasattr(d, 'close'): d.close()
            except Exception as e:
                self.logger.error(f"GPIO解放エラー: {e}")

            # カメラリソースの解放
            try:
                for c in getattr(self, 'caps', {}).values():
                    c.release()
                self._close_qr_camera()
            except Exception as e:
                self.logger.error(f"カメラ解放エラー: {e}")

            if PYGAME_AVAILABLE:
                try:
                    pygame.mixer.quit()
                except Exception: pass

            self.root.destroy()
            self.logger.info("シャットダウン完了")


    def update_clock(self):
        now = datetime.datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        self.lbl_clock.config(text=now)
        self.root.after(1000, self.update_clock)

    def _monitor_storage(self):
        """保存フォルダの容量を確認し、上限を超えた場合は古い画像から削除する（10分おき・非同期）"""
        _INTERVAL_MS = 10 * 60 * 1000  # 10分
        
        def _thread_task():
            try:
                st = self.settings.data.get("storage", {})
                if not st.get("auto_delete_enabled", False):
                    return

                max_gb = float(st.get("max_results_gb", 0))
                if max_gb <= 0:
                    return

                res_dir = Path(self.get_results_dir())
                images_dir = res_dir / "images"
                if not images_dir.exists():
                    return

                # 全画像ファイルを更新日時昇順（古い順）でリストアップ
                # ※ 大量のファイル走査が発生するため、このスレッド内で実行
                img_files = sorted(
                    [f for f in images_dir.rglob("*") if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png")],
                    key=lambda f: f.stat().st_mtime
                )
                total_size = sum(f.stat().st_size for f in img_files)

                # ディスクの空き容量をチェック
                import shutil
                usage = shutil.disk_usage(res_dir)
                free_gb = usage.free / (1024 ** 3)
                max_bytes = max_gb * (1024 ** 3)

                needs_deletion = False
                target_bytes = total_size

                # (1) 画像フォルダの総使用量が設定上限を超過している場合
                if total_size > max_bytes:
                    needs_deletion = True
                    target_bytes = max_bytes * 0.9  # 上限の90%まで減らす
                # (2) ディスク全体の空き容量が 1.0 GB を切った場合（フェイルセーフ）
                elif free_gb < 1.0:
                    needs_deletion = True
                    # 空きを増やすため、現在の画像フォルダサイズから 1GB 分減らす
                    target_bytes = max(0, total_size - (1.0 * 1024**3))

                if not needs_deletion:
                    return

                self.logger.info(f"[容量監視] 削除開始。画像サイズ: {total_size/(1024**3):.2f} GB / 空き容量: {free_gb:.2f} GB")

                deleted_count = 0
                first_deleted = None
                last_deleted = None

                for f in img_files:
                    if total_size <= target_bytes:
                        break
                    try:
                        file_size = f.stat().st_size
                        f_name = f.name
                        f.unlink()
                        if f.parent.parent == images_dir / "REC":
                            self.rec_counter.discard(f.parent.name, f_name)
                        total_size -= file_size
                        deleted_count += 1

                        if first_deleted is None:
                            first_deleted = f_name
                        last_deleted = f_name

                    except Exception as e:
                        self.logger.warning(f"[容量監視] 削除失敗: {f.name} - {e}")

                if deleted_count > 0:
                    self._request_rec_count_refresh()
                    self.logger.info(
                        f"[容量監視] {deleted_count} 件の画像を削除完了。"
                        f" (削除範囲: {first_deleted} ～ {last_deleted})。"
                        f" 残画像サイズ: {total_size/(1024**3):.2f} GB"
                    )
            except Exception as e:
                self.logger.error(f"[容量監視] エラー: {e}")
            finally:
                # 終わったら次のタイマーをセット (スレッド内からでも root.after は安全に呼べる)
                if self.running:
                    self.root.after(_INTERVAL_MS, self._monitor_storage)

        # 非同期実行
        t = threading.Thread(target=_thread_task, daemon=True)
        t.start()

    def get_commit_str(self, for_ui=False, commit_val=None):
        num = self.commit_number if commit_val is None else float(commit_val)
        st_sys = self.settings.data.get("system", {})
        is_half_step = bool(st_sys.get("commit_half_step", False))
        # 自動読取で番号がまだ確定していない間は、画面は「----」、ファイル名は 0000 とする
        known = getattr(self, "commit_known", True)
        if is_half_step:
            is_fr = (num % 1.0 < 0.25)
            tag = "Fr" if is_fr else "Rr"
            c_int = int(num)
            if for_ui:
                return f"{c_int:04d} {tag}" if known else f"---- {tag}"
            return f"{c_int:04d}{tag}" if known else f"0000{tag}"
        else:
            if not known:
                return "----" if for_ui else "0000"
            return f"{int(num):04d}"

    def adjust_commit(self, delta):
        st_sys = self.settings.data.get("system", {})
        is_half_step = bool(st_sys.get("commit_half_step", False))
        step = 0.5 if is_half_step else 1.0

        self.commit_number += delta * step
        # 自動読取で番号が未確定（0 から数えている）間は、1 未満でも折り返さない
        lowest = 1.0 if self.commit_known else 0.0
        if self.commit_number > 9999.0:
            self.commit_number = 1.0
        elif self.commit_number < lowest:
            self.commit_number = 9999.0
        # UI更新はメインスレッド経由で実行（Tkinterスレッドセーフ対応）
        self.root.after(0, lambda: self.v_commit.set(self.get_commit_str(for_ui=True)))

    def update_commit_display(self):
        commit_font, commit_width = get_commit_display_style(
            bool(self.settings.data.get("system", {}).get("commit_half_step", False))
        )
        self.lbl_commit.config(font=commit_font, width=commit_width)
        self.v_commit.set(self.get_commit_str(for_ui=True))

    def manual_commit_set(self):
        is_half_step = bool(self.settings.data.get("system", {}).get("commit_half_step", False))
        d = TenKeyDialog(self.root, "コミット番号設定", self.commit_number, is_half_step)
        if d.result is not None:
            self.commit_number = float(d.result)
            self.commit_known = True
            self.v_commit.set(self.get_commit_str(for_ui=True))

    def manual_commit_set_initial(self):
        try:
            is_half_step = bool(self.settings.data.get("system", {}).get("commit_half_step", False))
            if self.is_commit_ocr_mode():
                # 番号は生産情報から読むため入力しない。ドアラインだけ最初のワークの Fr/Rr を選ぶ
                start_rr = False
                if is_half_step:
                    start_rr = (ask_door_start_side(self.root) == "Rr")
                self.set_commit_unknown(start_rr)
                self.logger.info(f"コミット番号: 文字認識で読み取り（最初のワーク: {'Rr' if start_rr else 'Fr'}）"
                                 if is_half_step else "コミット番号: 文字認識で読み取り")
                return
            d = TenKeyDialog(self.root, "開始コミット番号", self.commit_number, is_half_step)
            if d.result is not None:
                self.commit_number = float(d.result)
                self.v_commit.set(self.get_commit_str(for_ui=True))
        except Exception as e:
            self.logger.error(f"初期コミット番号設定エラー: {e}")

    def set_commit_unknown(self, start_rr=False):
        """自動読取の起動時: 番号を未確定にする（最初に読めた番号から始める）"""
        self.commit_number = 0.5 if start_rr else 0.0
        self.commit_known = False
        self._commit_disp = ("未読取", COLOR_TEXT_SUB)
        self.v_commit.set(self.get_commit_str(for_ui=True))

    def _get_output_lock(self):
        """出力タイマー排他ロックを取得（未初期化時は遅延生成）"""
        if not hasattr(self, "_output_lock") or self._output_lock is None:
            self._output_lock = threading.Lock()
        return self._output_lock

    def _cancel_timer_locked(self, attr_name):
        """_output_lock 保持下で指定タイマーをキャンセルする"""
        t = getattr(self, attr_name, None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
            setattr(self, attr_name, None)

    def _cancel_all_output_timers(self):
        """すべてのGPIO出力タイマーをキャンセルする"""
        with self._get_output_lock():
            for attr in ("_ng_off_timer", "_ok_off_timer", "_skip_off_timer"):
                self._cancel_timer_locked(attr)

    def _activate_ok_or_skip_output(self, target, out_dev, duration_sec):
        """OK または SKIP 出力を指定時間だけ ON にする（NG出力は一切解除しない）"""
        if not out_dev:
            return
        timer_attr = "_ok_off_timer" if target == "ok" else "_skip_off_timer"
        with self._get_output_lock():
            self._cancel_timer_locked(timer_attr)
            try:
                sec = float(duration_sec)
            except (TypeError, ValueError):
                sec = 0.0
            if sec <= 0:
                return
            try:
                out_dev.on()
            except Exception:
                return

            timer_holder = [None]

            def _off_later():
                with self._get_output_lock():
                    if getattr(self, timer_attr, None) is not timer_holder[0]:
                        return
                    setattr(self, timer_attr, None)
                    try:
                        out_dev.off()
                    except Exception:
                        pass

            timer = threading.Timer(max(0.01, sec), _off_later)
            timer.daemon = True
            timer_holder[0] = timer
            setattr(self, timer_attr, timer)
            timer.start()

    @staticmethod
    def _get_ng_output_sec(inference_cfg):
        """NG信号とNGブザーを出す秒数を返す。停止操作まで保持する設定なら None"""
        if bool(inference_cfg.get("ng_output_hold", False)):
            return None
        try:
            sec = float(str(inference_cfg.get("ng_output_time", 0.5)).strip())
        except (TypeError, ValueError):
            sec = 0.5
        return sec if 0 < sec < float("inf") else 0.5

    def _activate_ng_output(self, inference_cfg):
        """NG GPIO出力とブザーを起動する。NG出力解除は指定時間経過または stop_buzzer のみで行う"""
        if self.out_ng:
            with self._get_output_lock():
                self._cancel_timer_locked("_ng_off_timer")
                ng_sec = self._get_ng_output_sec(inference_cfg)
                if ng_sec is None:
                    # 常時出力（ブザー停止ボタンまたはGPIOリセットで手動OFF）
                    try:
                        self.out_ng.on()
                    except Exception:
                        pass
                else:
                    try:
                        self.out_ng.on()
                    except Exception:
                        ng_sec = 0.0

                    if ng_sec > 0:
                        timer_holder = [None]

                        def _ng_off():
                            with self._get_output_lock():
                                if getattr(self, "_ng_off_timer", None) is not timer_holder[0]:
                                    return
                                self._ng_off_timer = None
                                if self.out_ng:
                                    try:
                                        self.out_ng.off()
                                    except Exception:
                                        pass

                        timer = threading.Timer(max(0.01, ng_sec), _ng_off)
                        timer.daemon = True
                        timer_holder[0] = timer
                        self._ng_off_timer = timer
                        timer.start()

        self._play_ng_buzzer(inference_cfg)

    def _play_ng_buzzer(self, inference_cfg):
        """NGブザーを鳴らす。止まる条件はNG信号と同じ（指定時間の経過または stop_buzzer のみ）"""
        bp = inference_cfg.get("buzzer_path", "")
        if not (bp and PYGAME_AVAILABLE and os.path.exists(bp)):
            return
        with self._get_output_lock():
            self._cancel_timer_locked("_ng_buzzer_off_timer")
            try:
                _ensure_mixer()
                pygame.mixer.stop()  # OK音が残っていれば止める
                pygame.mixer.music.load(bp)
                pygame.mixer.music.play(-1)
            except Exception as e:
                self.logger.error(f"NGブザーを再生できませんでした: {bp} - {e}")
                return

            ng_sec = self._get_ng_output_sec(inference_cfg)
            if ng_sec is None:
                return
            timer_holder = [None]

            def _buzzer_off():
                with self._get_output_lock():
                    if getattr(self, "_ng_buzzer_off_timer", None) is not timer_holder[0]:
                        return
                    self._ng_buzzer_off_timer = None
                    try:
                        if pygame.mixer.get_init():
                            pygame.mixer.music.stop()
                    except Exception as e:
                        self.logger.error(f"NGブザーを停止できませんでした: {e}")

            timer = threading.Timer(max(0.01, ng_sec), _buzzer_off)
            timer.daemon = True
            timer_holder[0] = timer
            self._ng_buzzer_off_timer = timer
            timer.start()

    def _play_ok_buzzer(self, inference_cfg):
        """OK音を1回鳴らす。NGブザーを止めないよう、別のチャンネルで重ねて再生する"""
        bp = inference_cfg.get("ok_buzzer_path", "")
        if not (bp and PYGAME_AVAILABLE and os.path.exists(bp)):
            return
        try:
            _ensure_mixer()
            pygame.mixer.stop()  # 前回のOK音が残っていれば止める（NGブザーには影響しない）
            pygame.mixer.Sound(bp).play()
        except Exception as e:
            self.logger.error(f"OK音を再生できませんでした: {bp} - {e}")

    def stop_buzzer(self):
        """NG出力・ブザーを停止する（画面ボタンクリックまたはGPIOリセット入力）"""
        with self._get_output_lock():
            self._cancel_timer_locked("_ng_off_timer")
            self._cancel_timer_locked("_ng_buzzer_off_timer")
            if self.out_ng:
                try:
                    self.out_ng.off()
                except Exception:
                    pass
        if PYGAME_AVAILABLE and pygame.mixer.get_init():
            try:
                pygame.mixer.music.stop()
                pygame.mixer.stop()
            except Exception:
                pass
        self.logger.info("NG出力・ブザーを停止しました（手動/GPIOリセット）")

    def toggle_output_pin_by_num(self, pin: int, turn_on: bool) -> bool:
        """設定画面からのテスト点灯（物理/仮想ピンのON/OFFトグル切替）"""
        try:
            if not hasattr(self, "_test_output_devices"):
                self._test_output_devices = {}

            def _pin_num(dev):
                """gpiozero の OutputDevice / MockDevice いずれでも BCM 番号 (int) を返す"""
                p = getattr(dev, "pin", None)
                if p is None:
                    return -1
                # gpiozero 実機: dev.pin は Pin オブジェクト、.number が BCM 番号
                if hasattr(p, "number"):
                    return int(p.number)
                # モック: dev.pin は直接 int
                try:
                    return int(p)
                except (TypeError, ValueError):
                    return -1

            target_dev = None
            # まず起動時に初期化済みの out_ok / out_ng / out_skip / out_busy から探す（再初期化不要）
            for dev in (getattr(self, "out_ok", None), getattr(self, "out_ng", None),
                        getattr(self, "out_skip", None), getattr(self, "out_busy", None)):
                if dev is not None and _pin_num(dev) == int(pin):
                    target_dev = dev
                    break

            # 見つからなければキャッシュ済みテスト用デバイスを探す
            if target_dev is None:
                if pin in self._test_output_devices:
                    target_dev = self._test_output_devices[pin]
                else:
                    # 既存デバイスを outputs 辞書からも検索
                    for dev in self.outputs.values():
                        if _pin_num(dev) == int(pin):
                            target_dev = dev
                            break
                    # それでも見つからない場合のみ新規作成
                    if target_dev is None:
                        target_dev = OutputDevice(pin)
                        self._test_output_devices[pin] = target_dev

            if turn_on:
                target_dev.on()
            else:
                target_dev.off()
            self.logger.info(f"出力ピン BCM {pin} テスト点灯: {'ON' if turn_on else 'OFF'}")
            return True
        except Exception as e:
            self.logger.error(f"出力ピンテストエラー (BCM {pin}): {e}")
            return False

    def reset_test_outputs(self):
        """テスト点灯用に出力したピンをすべて消灯(OFF)にする"""
        try:
            self._cancel_all_output_timers()
            for attr in ("out_ok", "out_ng", "out_skip", "out_busy"):
                dev = getattr(self, attr, None)
                if dev:
                    dev.off()
            if hasattr(self, "_test_output_devices"):
                for dev in self._test_output_devices.values():
                    try:
                        dev.off()
                    except Exception:
                        pass
                self._test_output_devices.clear()
        except Exception as e:
            self.logger.error(f"テスト出力リセットエラー: {e}")

    def clear_history(self):
        if messagebox.askyesno("確認", "NG履歴を削除しますか？"):
            self.ng_history.clear()
            self.lb_history.delete(0, tk.END)

    def open_results_folder(self):
        """結果画像フォルダをOSのファイルマネージャーで開く"""
        folder = self.get_results_dir() / "images"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(folder))
            elif sys.platform.startswith("linux"):
                import subprocess
                subprocess.Popen(["xdg-open", str(folder)])
            else:
                import subprocess
                subprocess.Popen(["open", str(folder)])
        except Exception as e:
            self.logger.error(f"結果フォルダを開けませんでした: {e}")
            messagebox.showerror("エラー", f"フォルダを開けませんでした:\n{folder}", parent=self.root)

    def on_history_double_click(self, e=None):
        s = self.lb_history.curselection()
        # ダブルクリック時に選択が空の場合、イベント座標から最近傍アイテムを判定
        if not s and e is not None and hasattr(e, "y"):
            try:
                idx = self.lb_history.nearest(e.y)
                if 0 <= idx < self.lb_history.size():
                    self.lb_history.selection_clear(0, tk.END)
                    self.lb_history.selection_set(idx)
                    s = (idx,)
            except Exception:
                pass
        if not s:
            return

        sel_idx = s[0]
        target_idx = len(self.ng_history) - 1 - sel_idx
        if target_idx < 0 or target_idx >= len(self.ng_history):
            self.logger.warning(f"NG履歴インデックス範囲外: sel={sel_idx}, total={len(self.ng_history)}")
            return
        rec = self.ng_history[target_idx]
        res_dir = self.get_results_dir()
        dir_ng = res_dir / "images" / "NG"

        # 同コミット番号の全ファイルを対象に絞り込む（新フォーマット NG_*_コミット番号_* および旧フォーマット NG_コミット番号_* の両対応）
        commit_str = rec.get("commit_str")
        if not commit_str:
            try:
                commit_str = f"{int(rec['commit']):04d}"
            except:
                commit_str = str(rec['commit'])
        all_imgs = sorted(set(list(dir_ng.glob(f"NG_*_{commit_str}_*")) + list(dir_ng.glob(f"NG_{commit_str}_*"))))

        # 過去のコミットズレバグに対する救済フォールバック（手前のコミット番号を探索）
        if not all_imgs:
            try:
                c_val = float(rec['commit'])
                is_half = (c_val % 1.0 != 0)
                prev_val = c_val - (0.5 if is_half else 1.0)
                fallback_str = self.get_commit_str(commit_val=prev_val)
                fallback_imgs = sorted(set(list(dir_ng.glob(f"NG_*_{fallback_str}_*")) + list(dir_ng.glob(f"NG_{fallback_str}_*"))))
                if fallback_imgs:
                    all_imgs = fallback_imgs
                    self.logger.info(f"NG詳細フォールバック探索で画像を発見: #{commit_str} -> #{fallback_str}")
            except Exception as e:
                self.logger.debug(f"フォールバック探索例外: {e}")

        # NG発生時刻が記録されていれば、同じ日付のファイルのみに絞る
        rec_time = rec.get("time")
        if rec_time is not None:
            rec_date = rec_time.date()
            imgs = [
                f for f in all_imgs
                if datetime.datetime.fromtimestamp(f.stat().st_mtime).date() == rec_date
            ]
            # フィルタ後が0件（日をまたいだ保存等）のときは全件表示
            if not imgs:
                imgs = all_imgs
        else:
            imgs = all_imgs

        if not imgs:
            messagebox.showinfo("情報", f"#{commit_str} の画像ファイルが見つかりません。\n保存先: {dir_ng}", parent=self.root)
            return

        # 既存の詳細ダイアログがあれば一度閉じて新しく作成（ウィンドウ重複・多重起動防止）
        if hasattr(self, "_ng_detail_top") and self._ng_detail_top and self._ng_detail_top.winfo_exists():
            try:
                self._ng_detail_top.destroy()
            except Exception:
                pass

        # ---- スクロール対応の大きな画像ビューワー ----
        top = tk.Toplevel(self.root)
        self._ng_detail_top = top
        top.title(f"NG詳細 #{commit_str} ({len(imgs)}枚)")
        top.configure(bg=COLOR_BG_MAIN)
        top.transient(self.root)

        # ウィンドウサイズを画面の85%に設定
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        win_w = int(sw * 0.85)
        win_h = int(sh * 0.85)
        top.geometry(f"{win_w}x{win_h}")

        # タイトルラベル
        tk.Label(top, text=f"NG #{commit_str} — {len(imgs)}枚", font=FONT_LARGE,
                 bg=COLOR_BG_MAIN, fg=COLOR_NG).pack(pady=(10, 0))

        # スクロール可能フレーム
        frame_outer = tk.Frame(top, bg=COLOR_BG_MAIN)
        frame_outer.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        canvas_scroll = tk.Canvas(frame_outer, bg=COLOR_BG_MAIN, highlightthickness=0)
        scrollbar = tk.Scrollbar(frame_outer, orient=tk.VERTICAL, command=canvas_scroll.yview)
        canvas_scroll.configure(yscrollcommand=scrollbar.set)

        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas_scroll.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        inner = tk.Frame(canvas_scroll, bg=COLOR_BG_MAIN)
        canvas_scroll.create_window((0, 0), window=inner, anchor="nw")

        def _on_inner_configure(event):
            canvas_scroll.configure(scrollregion=canvas_scroll.bbox("all"))
        inner.bind("<Configure>", _on_inner_configure)

        # マウスホイールでスクロール
        def _on_mousewheel(event):
            canvas_scroll.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas_scroll.bind_all("<MouseWheel>", _on_mousewheel)
        top.bind("<Destroy>", lambda e: canvas_scroll.unbind_all("<MouseWheel>"))

        # 画像を縦に並べて表示
        img_max_w = int(win_w * 0.82)
        img_max_h = int(sh * 0.65)

        for f in imgs:
            t_im = None
            # 書き込み直後のファイルや破損に備え、最大3回リトライ
            for retry in range(3):
                try:
                    if f.exists() and f.stat().st_size == 0:
                        time.sleep(0.08)
                        continue
                    im = Image.open(f)
                    # 高速リサイズ (BILINEAR) でラズパイのCPU負荷を軽減しUIフリーズを防ぐ
                    im.thumbnail((img_max_w, img_max_h), Image.BILINEAR)
                    t_im = ImageTk.PhotoImage(im)
                    break
                except Exception as ex:
                    if retry < 2:
                        time.sleep(0.1)
                    else:
                        self.logger.error(f"NG画像読み込みエラー: {f.name} - {ex}")

            if t_im is not None:
                # ファイル名ラベル
                tk.Label(inner, text=f.name, font=FONT_NORMAL,
                         bg=COLOR_BG_MAIN, fg=COLOR_TEXT_SUB).pack(anchor="w", padx=10, pady=(10, 2))
                # 画像ラベル
                lbl = tk.Label(inner, image=t_im, bg=COLOR_BG_MAIN)
                lbl.image = t_im  # 参照保持
                lbl.pack(padx=10, pady=(0, 5))

        # 閉じるボタン
        def _close_top():
            self._ng_detail_top = None
            top.destroy()

        top.protocol("WM_DELETE_WINDOW", _close_top)
        tk.Button(top, text="閉じる", font=FONT_BOLD, bg="#546E7A", fg="white",
                  relief="flat", padx=20,
                  command=_close_top).pack(pady=10)

    def show_main_help(self):
        help_data = {
            "概要": "AIを用いた部品の欠落・個数検査システムです。\n\n【基本的な流れ】\n1. 設定画面でカメラや判定条件を整える。\n2. コミット番号を設定する。\n3. トリガー待ち状態になります。設定された順序（上から順）でトリガーが入ると、撮影・判定が行われます。",
            "検査モード": "自動判定を行う通常モードです。\n・トリガーが順番通りに入ると判定が開始されます。\n・設定された条件（個数など）を満たせばOK信号を出力します。\n・判定結果（OK/NG/SKIP）フォルダに画像を自動保存します。\n・カメラの映像が取れない、AIモデルを読み込めないなど、正しく判定できないときは必ずNGになります。画面に表示された原因を確認してください。",
            "撮影モード": "判定を行わず、画像を収集するモードです。\n・リトライ回数分の画像を全て保存し、学習用データの収集に使用します。\n・仕様・カメラ・トリガーごとに集まった枚数を、少ない順で表示します（場所は操作パネルのNG履歴の位置。画面が小さいときはカメラプレビューの下）。\n・枚数はフォルダ内の画像の数です。画像を移動・削除したときは「撮影モード」ボタンを押すと数え直します。",
            "コミット番号": "ファイル名に含まれる管理番号です。\n・1サイクル（全トリガー完了）ごとに自動で+1されます。\n・「番号入力」から手動設定も可能です。\n・ドアライン対応: 設定局→システムタブで「0.5刻み」を有効にすると、コミット番号が0.5刻みで進みます（テンキーの「.5」ボタンで小数入力可能）。\n・QR方式では、カメラタブの「コミット番号」を「文字認識で読み取り」にすると、QRと同じ生産情報の4桁の番号を文字認識（OCR）で読み取ります。起動時の番号入力は不要です（ドアラインは最初のワークの Fr/Rr を選択）。読めないときは前の番号+1で続け、番号が飛んだときは操作パネルとログで知らせます。",
            "NG履歴とお知らせ": "最近のNG判定が簡易表示されます。\n・ダブルクリックで画像を確認できます。\n・ステータスバーには現在の「撮影中」「検査中」などの状態が表示されます。\n・NG信号とNGブザーは、設定した時間が経過するか「ブザー停止」を押すまで続きます。次の検査がOKになっても止まりません。",
            "AI判定設定": "設定局→システムタブで変更できます。\n・「判定しきい値」: AIの自信度がこの値以上なら「検出した」とみなします。\n・「重複判定しきい値」: 検出した枠同士がどれくらい重なっていたら同一部品（重複）とみなすかの基準値です。値を下げると、重なりが小さくても同一部品と判定し、検出枠を1つにまとめやすくなります（デフォルト 0.7）。\n・「遅延サイクル数」: トリガー時のパターン情報をNサイクル後の検査に遅延適用します。パターン情報が次サイクル以降に確定するラインで使用します。"
        }
        HelpWindow(self.root, "操作ヘルプ", help_data)

    def open_settings(self):
        # 設定画面を開く。
        # NOTE: 以前は競合回避のためここでカメラを解放していましたが、
        # 判定しきい値のライブプレビューを有効にするため、維持するように変更します。
        # with self.camera_lock:
        #     temp_caps = self.caps
        #     self.caps = {}
        # 
        # for cap in temp_caps.values():
        #     cap.release()
        self.settings_open = True
        self.logger.info("設定画面を開きました。設定画面が閉じるまで検査処理をスキップします。")
        self.root.update_idletasks()
        SettingsDialog(self.root, self.settings, self.on_settings_closed)

    def reset_delay_pattern_queue(self):
        """仕様情報遅延キューと経過サイクル数をリセットする"""
        self.delay_pattern_queue.clear()
        self.delay_commit_queue.clear()
        self.elapsed_cycles = 0.0
        self.cycle_is_delayed_skip = False
        if self.cycle_active_pat_id == DELAYED_SKIP_PATTERN_ID:
            self.cycle_active_pat_id = None
        self._prune_qr_errors()
        self.logger.info("仕様情報遅延キューをリセットしました")

    def on_settings_closed(self):
        self.settings_open = False
        self.logger.info("設定画面が閉じられました。検査処理を再開します。")
        # コミット番号の決め方が変わった場合に備え、OCRの利用可否を調べ直す
        commit_ocr.clear_availability_cache()
        self._commit_ocr_warned = False
        self._commit_disp = None
        if not self.is_commit_ocr_mode():
            self.commit_known = True   # トリガーで歩進する方式では常に番号が決まっている
        self.setup_hardware()
        self.load_model()
        self.v_mode.set(self.settings.data["inference"].get("mode", "inspection"))
        self.update_commit_display()
        self.update_mode_ui()
        self.update_rec_count_ui()
        self.update_input_mode_ui()
        self.refresh_mock_ui()

    def update_mode_ui(self):
        m = self.v_mode.get()
        if m == "inspection":
            self.btn_insp.config(bg=COLOR_ACCENT, fg="black")
            self.btn_rec.config(bg=COLOR_BG_INPUT, fg=COLOR_TEXT_SUB)
            if self.model is None and not self._is_simulation_mode():
                self.update_status(f"検査モード 待機中 ({JUDGE_ERR_NO_MODEL})", COLOR_NG)
            else:
                self.update_status("検査モード 待機中", COLOR_BG_PANEL)
        else:
            self.btn_insp.config(bg=COLOR_BG_INPUT, fg=COLOR_TEXT_SUB)
            self.btn_rec.config(bg=COLOR_WARNING, fg="black")
            self.update_status("撮影モード 実行中", COLOR_ACCENT)

    # ------------------------------------------------------------------
    # 撮影枚数の表示（撮影モード）
    # ------------------------------------------------------------------
    def update_rec_count_ui(self):
        """撮影モードなら枚数を表示してフォルダを数え直し、検査モードなら隠す"""
        self._place_rec_count()
        if self.v_mode.get() == "inspection":
            return
        self.refresh_rec_counts()
        # 起動直後でも、画面の処理が始まってから別スレッドで数える
        self.root.after(0, lambda: threading.Thread(target=self._scan_rec_counts, daemon=True).start())

    def _place_rec_count(self):
        """
        撮影枚数の表示場所を決める。撮影モードでは操作パネルのNG履歴の場所に表示し、
        画面が小さく操作パネルに空きがないときは、カメラプレビューの下に表示する。
        """
        if self.v_mode.get() == "inspection":
            place = "hidden"
        else:
            space = self._pnl_bottom.winfo_y() - (self.lbl_input_mode.winfo_y() + self.lbl_input_mode.winfo_height())
            place = "panel" if space >= 160 else "preview"
        if place == self._rec_place:
            return
        self._rec_place = place

        self.rec_frm.pack_forget()
        self.lbl_history_title.pack_forget()
        self.history_frm.pack_forget()
        if place == "panel":
            self.rec_frm.pack(in_=self._pnl, side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=(10, 5))
        else:
            self.lbl_history_title.pack(side=tk.TOP, pady=(10, 2))
            self.history_frm.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=(0, 5))
        if place == "preview":
            self.txt_rec_count.config(height=4)
            self.rec_frm.pack(in_=self.v_frm.master, side=tk.BOTTOM, fill=tk.X, before=self.v_frm, pady=(5, 0))
        else:
            self.txt_rec_count.config(height=1)
        self.rec_frm.lift()

    def _scan_rec_counts(self):
        """RECフォルダの画像を数える（別スレッドで実行）"""
        try:
            self.rec_counter.scan(self.get_results_dir() / "images" / "REC")
        except Exception as e:
            self.logger.error(f"撮影枚数の集計エラー: {e}")
        self._request_rec_count_refresh()

    def _on_rec_image_saved(self, path):
        """撮影モードの画像の保存に成功したときに枚数を加算する（保存スレッドから呼ばれる）"""
        self.rec_counter.add(path.parent.name, path.name)
        self._request_rec_count_refresh()

    def _request_rec_count_refresh(self):
        try:
            self.root.after(0, self.refresh_rec_counts)
        except Exception:
            pass  # 終了処理中

    def refresh_rec_counts(self):
        """撮影枚数の一覧を、少ない順に描き直す"""
        if self.v_mode.get() == "inspection":
            return
        if not self.rec_counter.ready:
            return
        counts = self.rec_counter.counts()
        rows, others = build_rows(counts, expected_targets(self.settings.data))
        self.lbl_rec_title.config(text=f"撮影枚数 (少ない順)  計{sum(counts.values())}枚")

        txt = self.txt_rec_count
        top = txt.yview()[0]
        txt.config(state=tk.NORMAL)
        txt.delete("1.0", tk.END)
        for n, label in rows:
            txt.insert(tk.END, f"\t{n}枚", ("row", "count" if n else "zero"), f"\t{label}\n", "row")
        if others:
            txt.insert(tk.END, "現在の設定にないフォルダ\n", ("row", "sub"))
            for n, label in others:
                txt.insert(tk.END, f"\t{n}枚\t{label}\n", ("row", "sub"))
        if not rows and not others:
            txt.insert(tk.END, "撮影した画像はありません\n", ("row", "sub"))
        txt.config(state=tk.DISABLED)
        txt.yview_moveto(top)

    # ------------------------------------------------------------------
    # プレビューループ
    # ------------------------------------------------------------------
    def _preview_loop(self):
        """Raspi 5向け軽量プレビューループ"""
        while self.running:
            # 検査中またはプレビュー一時停止中は更新をスキップ（CPU負荷削減）
            if self.preview_paused or self.inspecting:
                time.sleep(0.1)
                continue

            # 結果表示時間中は判定結果画像を固定表示する
            if time.time() < self.result_display_until:
                for cid, pil_img in list(self.result_display_frames.items()):
                    if not getattr(self.cam_labels.get(cid), 'is_updating', False):
                        self.cam_labels[cid].is_updating = True
                        def _upd_static(c=cid, img_data=pil_img):
                            if c in self.cam_labels:
                                try:
                                    tk_img = ImageTk.PhotoImage(img_data)
                                    self.cam_labels[c].config(image=tk_img)
                                    self.cam_labels[c].img = tk_img
                                except Exception: pass
                                finally:
                                    self.cam_labels[c].is_updating = False
                        self.root.after(0, _upd_static)
                time.sleep(0.1)
                continue

            t_start = time.time()
            
            # ロックの保持時間を最小限にするため、キャプチャ対象のリストをコピーして取得する
            with self.camera_lock:
                current_caps = list(self.caps.items())
            
            for cid, cap in current_caps:
                if self.preview_paused or self.inspecting:
                    break
                try:
                    with self.camera_lock:
                        if cid not in self.caps:
                            continue
                        grabbed = cap.grab()
                        if grabbed:
                            ret, frame = cap.retrieve()
                        else:
                            ret = False
                    if grabbed and ret:
                        self.last_frames[cid] = frame  # Numpy配列は新規生成されるためcopy不要（負荷削減）
                        # Tkinterのイベントキュー詰まりによるカクつきを防止
                        # (描画が追いつかない場合は、重いリサイズ・色変換・PIL変換そのものをスキップする)
                        if not getattr(self.cam_labels.get(cid), 'is_updating', False):
                            self.cam_labels[cid].is_updating = True
                            
                            def _upd_live(c=cid, f_data=frame):
                                if c in self.cam_labels:
                                    try:
                                        # 重い処理をルートスレッド（Tkinter）側に逃がさず、
                                        # かといって描画キューが詰まらないように制限をかける
                                        preview_res = self.settings.data["storage"].get("preview_res", "320x240")
                                        if preview_res != "プレビューなし":
                                            try:
                                                pw, ph = map(int, preview_res.split('x'))
                                            except Exception:
                                                pw, ph = 320, 240
                                            
                                            img = cv2.resize(f_data, (pw, ph), interpolation=cv2.INTER_LINEAR)
                                            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                                            pil_img = Image.fromarray(img)
                                            
                                            tk_img = ImageTk.PhotoImage(pil_img)
                                            self.cam_labels[c].config(image=tk_img)
                                            self.cam_labels[c].img = tk_img
                                    except Exception: pass
                                    finally:
                                        self.cam_labels[c].is_updating = False

                            self.root.after(0, _upd_live)
                except Exception as e:
                    self.logger.error(f"Preview error (cid={cid}): {e}")

            fps = self.settings.data["inference"].get("preview_fps", 10)
            elapsed = time.time() - t_start
            wait_time = max(0.01, (1.0 / max(0.1, float(fps))) - elapsed)
            time.sleep(wait_time)

    # ------------------------------------------------------------------
    # 画像保存
    # ------------------------------------------------------------------
    def save_result_images(self, result_type, frame, camera_name, pattern_name,
                           confidence=1.0, trig_name="Trig1", burst_index=None, commit_str=None):
        """命名規則に従って画像を保存する"""
        if frame is None:
            return None

        # 設定から解像度を取得してリサイズ
        if result_type == "REC":
            res_key = "res_record"
        elif result_type == "NG_RAW":
            # NG_RAW は NG と同じ解像度設定を使う
            res_key = "res_ng"
        else:
            res_key = f"res_{result_type.lower()}"
        res_setting = self.settings.data["storage"].get(res_key, "640x480")
        
        if res_setting == "保存しない":
            return None
            
        save_frame = frame
        if "x" in res_setting:
            try:
                w, h = map(int, res_setting.split("x"))
                save_frame = cv2.resize(frame, (w, h))
            except Exception: pass

        # ファイル名を組み立て: (判定結果)_(パターン名)_(カメラ名)_(トリガー名)_(コミット番号)_(信頼度)
        b_suffix = f"_{burst_index:02d}" if burst_index is not None else ""
        c_str = commit_str if commit_str is not None else self.get_commit_str()
        filename = (f"{result_type}_{pattern_name}_{camera_name}_{trig_name}_"
                    f"{c_str}{b_suffix}_{confidence:.2f}.jpg")

        # ファイル名に使えない文字を除去
        filename = "".join([c for c in filename if c not in '<>:"/\\|?*'])
        res_dir = self.get_results_dir()

        # 撮影モード(REC)はパターン・カメラ・トリガーごとのサブフォルダに分類保存
        if result_type == "REC":
            subfolder_name = rec_folder_name(pattern_name, camera_name, trig_name)
            save_dir = res_dir / "images" / result_type / subfolder_name
        else:
            save_dir = res_dir / "images" / result_type
        save_dir.mkdir(parents=True, exist_ok=True)
        
        save_path = save_dir / filename
        
        # [案C] 非同期保存: SDカードへの書き込みブロッキングを回避
        def _do_write(path, img, fname):
            if cv2.imwrite(str(path), img):
                self.logger.info(f"保存成功: {fname}")
                if result_type == "REC":
                    self._on_rec_image_saved(path)
            else:
                self.logger.error(f"保存失敗: {path}")
        threading.Thread(target=_do_write, args=(save_path, save_frame, filename), daemon=True).start()
            
        return save_path

    def append_to_csv(self, pattern_name, camera_name, class_name, detected_count, res_type, confidence, commit_str=None):
        """CSVファイルに判定結果を記録する（[P-5] 非同期書き込みでブロッキング解消）"""
        today = datetime.datetime.now().strftime('%Y%m%d')
        now_time = datetime.datetime.now().strftime('%Y/%m/%d %H:%M:%S')
        res_dir = self.get_results_dir()
        csv_dir = res_dir / "csv"
        csv_dir.mkdir(parents=True, exist_ok=True)
        csv_file = csv_dir / f"inspection_results_{today}.csv"

        file_exists = csv_file.exists()
        header = ["日時", "コミット番号", "パターン名", "カメラ名", "判定対象クラス名", "検出個数", "判定結果", "信頼度"]
        c_str = commit_str if commit_str is not None else self.get_commit_str()
        data = [now_time, c_str, pattern_name, camera_name, class_name, detected_count, res_type, f"{confidence:.2f}"]

        def _do_csv(path, row, hdr, needs_hdr):
            try:
                with open(path, 'a', encoding='utf-8-sig', newline='') as f:
                    writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
                    if needs_hdr:
                        writer.writerow(hdr)
                    writer.writerow(row)
            except Exception as e:
                self.logger.error(f"CSV書き込みエラー: {e}")

        threading.Thread(target=_do_csv, args=(csv_file, data, header, file_exists is False), daemon=True).start()

    def _evaluate_conditions(self, conditions, detections):
        """
        複数条件による判定を行う。

        Args:
            conditions: [{"class": "dog", "count": "2"}, {"class": "cat", "count": "1"}]
            detections: {"dog": 3, "cat": 1, ...} クラスごとの検出個数

        Returns:
            "OK" | "NG" | "SKIP"
        """
        # --- 判定ロジックの再確認用ログ ---
        self.logger.debug(f"DEBUG: evaluate_conditions - conditions={conditions}, detections={detections}")

        # 条件が空ならスキップ
        if not conditions:
            return "SKIP"

        # 全条件を満たすかチェック (AND条件)
        for cond in conditions:
            cls_name = cond.get("class", "").strip()
            count_val = cond.get("count")
            
            # 基準個数は空欄NG (空欄の場合は判定失敗とする)
            if count_val is None or str(count_val).strip() == "":
                self.logger.info(f"判定NG: 基準個数が設定されていません (クラス: {cls_name or '全検出数'})")
                return "NG"
                
            try:
                required = int(str(count_val).strip())
            except ValueError:
                self.logger.error(f"判定NG: 基準個数が不正な数値です ({count_val})")
                return "NG"

            # 対象クラスの検出数を取得
            if cls_name:
                actual = detections.get(cls_name, 0)
            else:
                # クラス未指定の場合は全クラスの合計
                actual = sum(detections.values())

            # 判定ロジック: 一致判定 (基準個数と同じならOK、それ以外はNG)
            if actual != required:
                self.logger.info(f"判定NG: {cls_name or '全検出数'} が不一致 (基準={required}, 実際={actual})")
                return "NG"
                    
        return "OK"

    def _capture_burst_images(self, retries, interval):
        """指定回数のバースト撮影を行い、フレームのリストを返す
        
        パフォーマンス改善: grab() でフレームをバッファし、ロック外で retrieve() する。
        これによりカメラロックの保持時間を最小化し、プレビューループをブロックしない。
        """
        captured_frames = []
        d = self.settings.data
        # カメラ名を取得。空白のみの場合はカメラIDをフォールバックとして使用する
        cam_names = {
            c["id"]: (c.get("name", "") or "").strip() or str(c["id"])
            for c in d["cameras"]
        }

        for shot_idx in range(max(1, retries)):
            # --- (1) すべてのカメラで grab() (フレーム取得の予約)
            # grab()済みの cap オブジェクト自体も保持する（デプロイ中に caps が差し替わっても retrieve() を正しいインスタンスに対して実行できる）
            with self.camera_lock:
                # 初回のショットの前に、カメラのバッファに溜まっている古いフレームを空読みして破棄する
                if shot_idx == 0:
                    for cid, cap in self.caps.items():
                        # 3回空読みして古いバッファをクリア
                        for _ in range(3):
                            cap.grab()

                grabbed = {}  # {cid: capオブジェクト}
                for cid, cap in self.caps.items():
                    if cap.grab():
                        grabbed[cid] = cap  # grab成功時はcap自体を保持

            # --- (2) ロック外で retrieve() (デコード処理) ---
            shot_data = []
            for cid, cap in grabbed.items():
                ret, frame = cap.retrieve()
                if ret:
                    shot_data.append((cid, cam_names.get(cid, cid), frame))

            if shot_data:
                captured_frames.append(shot_data)
            if shot_idx < retries - 1 and interval > 0:
                time.sleep(interval)
        return captured_frames

    def _predict_yolo(self, frame, threshold, iou_threshold):
        """
        YOLO推論を行う。ファイル名に記録するため低い信頼度まで検出し、判定と描画には設定しきい値以上だけを使う。
        戻り値: (しきい値以上に絞った推論結果, [(クラス名, 信頼度), ...] しきい値未満も含む)
        """
        with self.model_lock:
            res = self.model.predict(frame, conf=min(threshold, FILENAME_MIN_CONFIDENCE),
                                     iou=iou_threshold, half=self._use_half, verbose=False)[0]
        scores = [(res.names[int(b.cls[0])], float(b.conf[0])) for b in res.boxes]
        return res[[i for i, (_, conf) in enumerate(scores) if conf >= threshold]], scores

    @staticmethod
    def _filename_confidence(scores, conditions):
        """
        画像ファイル名に記録する信頼度を返す。
        判定条件にあるクラスの最大値で、設定しきい値未満でも下限以上ならその値、下限未満なら 0.0。
        検出クラスが空欄の条件があれば、全クラスを対象とする。
        """
        targets = {c.get("class", "").strip() for c in conditions}
        best = max((conf for cls, conf in scores if "" in targets or cls in targets), default=0.0)
        return best if best >= FILENAME_MIN_CONFIDENCE else 0.0

    def _inspect_frames(self, captured_frames, mode, is_skip, pat_id, trig_id, pat_name, trig_name, commit_str=None,
                        qr_error=None):
        """
        収集したフレームに対してAI推論と条件判定を行う（インクリメンタル判定）
        
        判定ロジック:
        - 検査モード: 各カメラ個別にOKまたはSKIPとなるまでリトライ判定を行う。
                      すべてのカメラがOKまたはSKIPを満たした時点でリトライをスキップ（早期終了）する。
        - 撮影モード: 全フレーム保存
        - qr_error 指定時（QR未登録・QRカメラ異常）: 検査モードではAI推論をせず全カメラNGとする
        - 映像・モデル・推論の異常で判定できないカメラは、検査モードでは必ずNGとする
          （条件欄に JUDGE_ERRORS の理由を入れる。映像がない場合、フレームは None）
        """
        d = self.settings.data
        final_best_frames = {}
        
        # [P-3] conditions をループ外でカメラ別にキャッシュ
        conditions_cache = {}  # {cid: [条件リスト]}
        if not is_skip and not qr_error and pat_id:
            stage = self.settings.data["patterns"][pat_id]["stages"].get(trig_id, {})
            
            # ドアライン対応時、Fr/Rrに応じた個別条件を優先取得
            st_sys = self.settings.data.get("system", {})
            is_half_step = bool(st_sys.get("commit_half_step", False))
            is_fr = (self.commit_number % 1.0 < 0.25)
            
            if is_half_step:
                cond_key = "conditions_fr" if is_fr else "conditions_rr"
                cond_data = stage.get(cond_key)
                if cond_data is None:
                    # 未設定時は従来の conditions をフォールバック
                    cond_data = stage.get("conditions", [])
            else:
                cond_data = stage.get("conditions", [])

            for cam in self.settings.data["cameras"]:
                cid = cam["id"]
                if isinstance(cond_data, list):
                    conditions_cache[cid] = cond_data
                else:
                    conditions_cache[cid] = cond_data.get(str(cid), [])

        # 今回1枚でも撮影できた全カメラIDのセット（1枚目だけ失敗したカメラも判定対象に含める）
        all_cids = {cid for shot_group in captured_frames for cid, _, _ in shot_group}

        satisfied_cameras = set()  # OKまたはSKIP判定が確定したカメラID

        for burst_idx, shot_group in enumerate(captured_frames):
            for cid, cam_name, frame in shot_group:
                # すでにOK/SKIP判定が確定しているカメラはリトライ評価しない
                if cid in satisfied_cameras:
                    continue

                # 入力画像フレームのバリデーション（破損・空画像の排除）
                if frame is None or not hasattr(frame, "shape") or frame.size == 0 or len(frame.shape) < 2 or frame.shape[0] == 0 or frame.shape[1] == 0:
                    self.logger.warning(
                        f"不正な画像フレームを検出 (カメラ: {cam_name}, shape: {getattr(frame, 'shape', None)})。スキップします。"
                    )
                    continue

                if mode == "recording":
                    # 撮影モード: バーストの全枚数を保存する
                    # 判定対象外時（SKIPパターン、またはそのカメラ・トリガーに対する判定条件が設定されていないとき）は
                    # 「保存しない」設定がONなら保存しない
                    is_this_cam_skip = is_skip or not conditions_cache.get(cid, [])
                    save_needed = not (is_this_cam_skip and d["storage"].get("res_record_skip", "") == "保存しない")
                    if save_needed:
                        # サイクル中は同じコミット番号を使用、バーストインデックスをファイル名に付与
                        self.save_result_images("REC", frame, cam_name, pat_name,
                                                trig_name=trig_name, burst_index=burst_idx + 1,
                                                commit_str=commit_str)
                    # satisfied_cameras への追加は全バースト処理後（最終バーストのみ）に行う
                    # ここでは追加しない → ループが全burst_idxを回りきるようにする
                    final_best_frames[(cid, cam_name)] = (frame, frame, "OK", 0.0, "-", "0", 0.0)
                else:
                    # ---- 推論実行 ----
                    detections = {}
                    confidence = 0.0
                    scores = []  # [(クラス名, 信頼度), ...] しきい値未満も含む
                    _yolo_res = None
                    use_sahi = False
                    sahi_boxes = []
                    frame_to_save = frame
                    judge_error = None  # 判定できなかった理由

                    conditions = conditions_cache.get(cid, [])
                    if qr_error:
                        res_type = "NG"
                        cond_summary = qr_error["detail"]
                        det_summary = "0"
                    elif is_skip or not conditions:
                        res_type = "SKIP"
                        total_detected = 0
                        cond_summary = "-"
                        det_summary = "0"
                    else:
                        if self.model:
                            try:
                                # 判定しきい値・重複判定しきい値を取得
                                threshold = d["inference"].get("threshold", 0.5)
                                iou_threshold = float(d["inference"].get("iou", 0.7))
                                use_sahi = bool(d["inference"].get("sahi_enabled", False)) and SAHI_AVAILABLE
                                sahi_boxes = []

                                if use_sahi:
                                    if self.sahi_model is None:
                                        self._init_sahi_model()
                                    if self.sahi_model is not None:
                                        slice_w = int(d["inference"].get("sahi_slice_width", 640))
                                        slice_h = int(d["inference"].get("sahi_slice_height", 640))
                                        overlap = float(d["inference"].get("sahi_overlap_ratio", 0.2))
                                        with self.model_lock:
                                            self.sahi_model.confidence_threshold = min(threshold, FILENAME_MIN_CONFIDENCE)
                                            sahi_res = get_sliced_prediction(
                                                frame,
                                                detection_model=self.sahi_model,
                                                slice_height=slice_h,
                                                slice_width=slice_w,
                                                overlap_height_ratio=overlap,
                                                overlap_width_ratio=overlap,
                                                postprocess_type="NMS",
                                                postprocess_match_threshold=iou_threshold,
                                                verbose=0
                                            )
                                        for obj in sahi_res.object_prediction_list:
                                            conf_val = float(obj.score.value)
                                            cls_name = obj.category.name
                                            scores.append((cls_name, conf_val))
                                            if conf_val < threshold:
                                                continue
                                            bbox = obj.bbox
                                            sahi_boxes.append((int(bbox.minx), int(bbox.miny), int(bbox.maxx), int(bbox.maxy), cls_name, conf_val))
                                    else:
                                        # SAHI初期化失敗時は通常YOLOへフォールバック
                                        _yolo_res, scores = self._predict_yolo(frame, threshold, iou_threshold)
                                else:
                                    _yolo_res, scores = self._predict_yolo(frame, threshold, iou_threshold)

                                # しきい値以上の検出だけを判定対象として、クラスごとの個数を集計
                                for cls_name, conf_val in scores:
                                    if conf_val >= threshold:
                                        detections[cls_name] = detections.get(cls_name, 0) + 1
                                        confidence = max(confidence, conf_val)

                            except Exception as e:
                                import traceback
                                self.logger.error(f"推論実行エラー: {e}")
                                self.logger.error(traceback.format_exc())
                                judge_error = JUDGE_ERR_INFERENCE
                                detections = {}
                                confidence = 0.0
                                scores = []
                                sahi_boxes = []
                                _yolo_res = None
                        elif not self._is_simulation_mode():
                            self.logger.error("AIモデルが読み込まれていないため判定できません。NGとします。")
                            judge_error = JUDGE_ERR_NO_MODEL
                        else:
                            # モックモードでモデル未設定のときだけ、模擬の検出結果を使う
                            detections = {"object": 1}
                            confidence = random.uniform(0.85, 0.99)
                            scores = [("object", confidence)]

                        total_detected = sum(detections.values())
                        if judge_error:
                            # 「0個ならOK」の条件でもOKにならないよう、条件判定をせずNGとする
                            res_type = "NG"
                            cond_summary = judge_error
                        else:
                            res_type = self._evaluate_conditions(conditions, detections)
                            cond_summary = ", ".join(
                                f"{c.get('class', '*')}x{c.get('count', '?')}" for c in conditions
                            ) if conditions else "-"
                        det_summary = ", ".join(f"{k}:{v}" for k, v in detections.items()) if detections else "0"

                    # 判定が OK または SKIP の場合は、このカメラの判定を確定（satisfied）とする
                    if res_type in ("OK", "SKIP"):
                        satisfied_cameras.add(cid)

                    # 最良フレーム選択（OK優先、またはNGだった場合の最新上書き。判定できなかった結果では上書きしない）
                    is_first_record = (cid, cam_name) not in final_best_frames
                    prev_was_ng = not is_first_record and final_best_frames[(cid, cam_name)][2] == "NG"
                    if is_first_record or res_type == "OK" or (prev_was_ng and not judge_error):
                        if use_sahi and sahi_boxes:
                            frame_to_save = self._draw_sahi_boxes(
                                frame, sahi_boxes,
                                model_names=self.model.names if self.model else None
                            )
                        elif _yolo_res is not None:
                            frame_to_save = _yolo_res.plot(conf=threshold)
                        final_best_frames[(cid, cam_name)] = (
                            frame_to_save, frame, res_type, confidence, cond_summary, det_summary,
                            self._filename_confidence(scores, conditions))

            # 検査モードにおいて、すべてのカメラの判定が OK または SKIP になったらリトライスキップ（早期終了）
            if mode == "inspection" and all_cids and all_cids.issubset(satisfied_cameras):
                self.logger.info(f"バースト撮影 {burst_idx + 1}回目で全カメラOK/SKIP判定確定。以降のリトライをスキップ")
                break

        # 判定が必要なのに有効な映像が1枚もないカメラはNGとする
        # （全カメラの撮影失敗は process_inspection でNG出力済みのため対象外）
        if mode == "inspection" and not is_skip and captured_frames:
            for cam in d["cameras"]:
                cid = cam["id"]
                cam_name = (cam.get("name", "") or "").strip() or str(cid)
                if (cid, cam_name) in final_best_frames or not (qr_error or conditions_cache.get(cid)):
                    continue
                self.logger.error(f"映像取得失敗: カメラ '{cam_name}' の有効な映像がないためNGとします。")
                final_best_frames[(cid, cam_name)] = (None, None, "NG", 0.0, JUDGE_ERR_NO_FRAME, "0", 0.0)

        # 撮影モードの場合、全バースト保存が完了した段階で satisfied_cameras を設定する
        if mode == "recording":
            satisfied_cameras.update(all_cids)

        # 最終判定結果を集約
        results = [val[2] for val in final_best_frames.values()]
        return results, final_best_frames

    def _get_trig_name(self, trig_id):
        """トリガーIDからトリガー名を取得する（空欄や空白文字の場合はトリガーIDをフォールバックとして返す）"""
        d = self.settings.data
        if not d or "gpio" not in d or "triggers" not in d["gpio"]:
            return str(trig_id)
        trig_info = next((t for t in d["gpio"]["triggers"] if t["id"] == trig_id), None)
        if trig_info:
            name = trig_info.get("name", "")
            if isinstance(name, str):
                name = name.strip()
            if name:
                return name
        return str(trig_id)

    def process_inspection(self, trig_id):
        """検査または撮影のメインプロセス"""
        d = self.settings.data
        inference_cfg = d["inference"]
        mode = inference_cfg.get("mode", "inspection")


        # --- トリガー順序制御 ---
        trig_list = [t["id"] for t in d["gpio"]["triggers"]]
        if not trig_list:
            self.logger.warning("トリガーが設定されていません。無視します。")
            return

        expected_trig = trig_list[self.cycle_trig_idx]
        if trig_id != expected_trig:
            expected_name = self._get_trig_name(expected_trig)
            received_name = self._get_trig_name(trig_id)
            self.logger.warning(f"順序外のトリガーを無視: 受信={received_name}, 期待={expected_name}")
            return

        # --- ステータス表示 (正当なトリガーの場合のみ) ---
        status_msg = "撮影中..." if mode == "recording" else "検査中..."
        self.update_status(status_msg, COLOR_ACCENT)
        
        # 検査中フラグを立てる（プレビュー停止）
        self.inspecting = True

        # 検査中(busy)出力をON（検査完了時にOFF）
        if self.out_busy:
            try:
                self.out_busy.on()
            except Exception:
                pass

        # 1つ目のトリガーが入った時点でその時のセレクター状態でパターンを固定する
        # cycle_active_pat_id が None でも、遅延SKIP中は専用IDが入るため fired_trigs で判定する
        if self.cycle_active_pat_id is None and len(self.cycle_fired_trigs) == 0:
            st_sys = self.settings.data.get("system", {})
            is_half_step = bool(st_sys.get("commit_half_step", False))
            is_fr = (self.commit_number % 1.0 < 0.25)
            delay_cycles = float(st_sys.get("delay_cycles", 0))

            if is_half_step and delay_cycles > 0:
                # --- ドアライン時の0.5単位遅延キュー同期 ---
                # 各 0.5 サイクル (Fr または Rr) ごとにパターンピンを取得しキューイング・デキュー
                raw_pat_id = self.resolve_current_pattern()
                self.delay_pattern_queue.append(raw_pat_id)
                self.delay_commit_queue.append(self.take_commit_read())

                if self.elapsed_cycles < delay_cycles:
                    self.cycle_active_pat_id = DELAYED_SKIP_PATTERN_ID
                    self.cycle_is_delayed_skip = True
                    self.logger.info(
                        f"[ドアライン遅延] 蓄積中 ({self.elapsed_cycles:.1f}/{delay_cycles:.1f} サイクル)。"
                        f" キュー長={len(self.delay_pattern_queue)}"
                    )
                else:
                    applied_pat_id = self.delay_pattern_queue.pop(0) if self.delay_pattern_queue else None
                    applied_commit = self.delay_commit_queue.pop(0) if self.delay_commit_queue else None
                    self.cycle_active_pat_id = applied_pat_id
                    self.cycle_is_delayed_skip = False
                    if is_fr:
                        # Rr の読取結果は使わず、Fr で決めた番号を引き継ぐ
                        self.apply_commit_read(applied_commit)

                    applied_pat_name = "SKIP"
                    if applied_pat_id and applied_pat_id in d.get("patterns", {}):
                        applied_pat_name = d["patterns"][applied_pat_id].get("name", "").strip() or str(applied_pat_id)
                    elif applied_pat_id:
                        applied_pat_name = str(applied_pat_id)

                    stage_label = "Fr" if is_fr else "Rr"
                    self.logger.info(
                        f"[ドアライン遅延] {stage_label}パターン適用: {applied_pat_name} (ID: {applied_pat_id})。"
                        f" キュー残={len(self.delay_pattern_queue)}"
                    )
                self.door_latch_pat_id = self.cycle_active_pat_id

            elif is_half_step and not is_fr and getattr(self, 'door_latch_pat_id', None) is not None:
                # ドアライン遅延なし Rr 時: Fr 時のパターンをそのまま引き継ぐ
                self.cycle_active_pat_id = self.door_latch_pat_id
                self.cycle_is_delayed_skip = False
                self.logger.info(
                    f"[ドアライン] Rrサイクル: Frパターンを引き継ぎ適用 (ID: {self.cycle_active_pat_id})"
                )
            else:
                raw_pat_id = self.resolve_current_pattern()
                raw_commit = self.take_commit_read()

                # --- 通常モードの遅延キュー制御 ---
                if delay_cycles > 0:
                    self.delay_pattern_queue.append(raw_pat_id)
                    self.delay_commit_queue.append(raw_commit)

                    if self.elapsed_cycles < delay_cycles:
                        self.cycle_active_pat_id = DELAYED_SKIP_PATTERN_ID
                        self.cycle_is_delayed_skip = True
                        self.logger.info(
                            f"[遅延キュー] 蓄積中 ({self.elapsed_cycles:.1f}/{delay_cycles:.1f} サイクル完了)。"
                            f" キュー長={len(self.delay_pattern_queue)}"
                        )
                    else:
                        applied_pat_id = self.delay_pattern_queue.pop(0) if self.delay_pattern_queue else None
                        applied_commit = self.delay_commit_queue.pop(0) if self.delay_commit_queue else None
                        self.cycle_active_pat_id = applied_pat_id
                        self.cycle_is_delayed_skip = False
                        self.apply_commit_read(applied_commit)

                        applied_pat_name = "SKIP"
                        if applied_pat_id and applied_pat_id in d.get("patterns", {}):
                            applied_pat_name = d["patterns"][applied_pat_id].get("name", "").strip() or str(applied_pat_id)
                        elif applied_pat_id:
                            applied_pat_name = str(applied_pat_id)

                        self.logger.info(
                            f"[遅延キュー] パターン適用: {applied_pat_name} (ID: {applied_pat_id})。"
                            f" キュー残={len(self.delay_pattern_queue)}"
                        )
                else:
                    self.cycle_active_pat_id = raw_pat_id
                    self.cycle_is_delayed_skip = False
                    self.apply_commit_read(raw_commit)

                if is_half_step:
                    self.door_latch_pat_id = self.cycle_active_pat_id

            self.cycle_fired_trigs = set()
            self.cycle_trig_idx = 0 # 念のため
            # ログ出力はパターンの名前が確定した後で行う

        # 固定されたパターンを使用
        pat_id = self.cycle_active_pat_id
        qr_error = self._get_qr_error(pat_id)
        if qr_error:
            # パターン不明のため、このサイクルは全トリガーでNGとする
            pat_name = qr_error["label"]
            is_skip = False
            required_trig_ids = set(trig_list)
        elif (
            not pat_id
            or pat_id == DELAYED_SKIP_PATTERN_ID
            or getattr(self, 'cycle_is_delayed_skip', False)
        ):
            pat_name = "SKIP"
            is_skip = True
            # スキップ時も他のパターンと同様、全トリガーを消化してからサイクル完了とする
            required_trig_ids = set(trig_list)
        else:
            pat = d["patterns"][pat_id]
            # パターン名を取得。空白のみの場合はパターンIDをフォールバックとして使用する
            pat_name = pat.get("name", "").strip() or str(pat_id)
            is_skip = False
            # このパターンに必要なトリガーを取得。
            # ただし GPIO に実際に設定されているトリガーのうち、
            # 条件が設定されている（1つ以上ある）トリガーのみに絞る
            # (設定トリガーが1つだけの場合でも正常にサイクルが完了できるようにする)
            configured_trig_ids = set(t["id"] for t in d["gpio"]["triggers"])
            required_trig_ids = set(
                tid for tid, stage in pat["stages"].items() 
                if stage.get("conditions")
            ) & configured_trig_ids
            
            if not required_trig_ids:
                # 全てのトリガーが条件なしの場合、少なくとも自分自身で完了する
                required_trig_ids = {trig_id}
        self._cycle_required_trigs = required_trig_ids  # 検査中にエラーが起きたときのサイクル完了判定に使う

        # 1つ目のトリガーの場合のみ開始ログ（名前解決後）
        if len(self.cycle_fired_trigs) == 0:
            self.logger.info(f"--- サイクル開始 (パターン: {pat_name}) ---")

        self.v_pat_name.set(pat_name)
        is_first_trigger = len(self.cycle_fired_trigs) == 0
        self.cycle_fired_trigs.add(trig_id)
        self.cycle_trig_idx += 1 # 次のトリガーへ
        if self.cycle_trig_idx >= len(trig_list):
            self.cycle_trig_idx = 0 # リストの最後まで来たら先頭に戻る

        # トリガー名を取得 (保存用ファイル名): ユーザーが設定した名前をそのまま使用する
        # ※ dialogs.py のバリデーションにより、空白のみの名前は保存できないため通常は空にならない
        # ※ ログ出力には _get_trig_name() を使用（IDへのフォールバック付き）
        trig_info = next((t for t in d["gpio"]["triggers"] if t["id"] == trig_id), None)
        trig_name = trig_info["name"].strip() if trig_info else str(trig_id)

        # 今回の検査・保存に使用するコミット番号をスナップショットとして確定
        current_commit_num = self.commit_number
        current_commit_str = self.get_commit_str(commit_val=current_commit_num)

        if qr_error and mode == "inspection" and is_first_trigger:
            self._save_unregistered_qr_image(qr_error, trig_name, current_commit_str)

        # --- 先行バースト撮影 ---
        # スキップパターン時はリトライなし（判定なしで保存のみなので1フレームのみ）
        retries = 1 if (is_skip or qr_error) else inference_cfg.get("max_retries", 5)
        interval = inference_cfg.get("burst_interval", 0.5)
        captured_frames = self._capture_burst_images(retries, interval)

        # --- 映像取得失敗時のNG出力（検査モード＆SKIPでない場合のみ） ---
        if mode == "inspection" and not is_skip and not captured_frames:
            self.logger.error("映像取得失敗: カメラからフレームを1枚も取得できませんでした。NG出力します。")
            self.update_status(f"NG (映像取得失敗) ({pat_name})", COLOR_NG)
            self.add_history(trig_id, commit_num=current_commit_num, commit_str=current_commit_str)
            self.append_to_csv(pat_name, "N/A", "映像取得失敗", "0", "NG", 0.0, commit_str=current_commit_str)

            with self._get_output_lock():
                self._cancel_timer_locked("_ok_off_timer")
                self._cancel_timer_locked("_skip_off_timer")
                if self.out_ok:
                    try: self.out_ok.off()
                    except Exception: pass
                if self.out_skip:
                    try: self.out_skip.off()
                    except Exception: pass
            self._activate_ng_output(inference_cfg)

            # サイクル完了処理はスキップせず通常通り進行させる
            # (以降の "--- 判定処理 ---" は空リストで通過し、GPIO出力はここで済み)

        # --- 判定処理 ---
        results, final_best_frames = self._inspect_frames(
            captured_frames, mode, is_skip, pat_id, trig_id, pat_name, trig_name,
            commit_str=current_commit_str, qr_error=qr_error
        )

        # --- 保存 & 記録 ---
        if mode == "recording":
            # commit_number は float（0.5刻みモード対応）のため確定した current_commit_str を使用する
            self.update_status(f"撮影保存完了 (#{current_commit_str})", COLOR_OK)
            # 撮影モード時は少し長めに完了表示を出し、連続動作を防ぐ
            time.sleep(1)
            # 撮影完了後にプレビューを再開する（inspecting フラグを解除）
            if self.out_busy:
                try: self.out_busy.off()
                except Exception: pass
            self.inspecting = False
            self.update_status("撮影モード 待機中", COLOR_ACCENT)
        elif mode == "inspection":
            display_frames = {}
            for (cid, cam_name), (frame, raw_frame, res_type, conf, cls_name, det_cnt, file_conf) in final_best_frames.items():
                self.logger.info(f"判定結果: カメラ={cam_name}, 条件={cls_name}, 検出数={det_cnt}, 結果={res_type}, 信頼度={conf:.2f}")
                if frame is None:
                    # 映像がないカメラは画像を保存できないため、CSVにだけ記録する
                    self.append_to_csv(pat_name, cam_name, cls_name, det_cnt, res_type, conf, commit_str=current_commit_str)
                    continue
                res_setting = d["storage"].get(f"res_{res_type.lower()}", "640x480")
                if res_setting != "保存しない":
                    self.save_result_images(res_type, frame, cam_name, pat_name, 
                                            confidence=file_conf, trig_name=trig_name,
                                            commit_str=current_commit_str)
                    if res_type == "NG":
                        save_ng_raw = bool(d.get("storage", {}).get("save_ng_raw", True))
                        if save_ng_raw:
                            # captured_frames からこのカメラ (cid) の全バースト生フレームを抽出して保存
                            cam_burst_frames = []
                            for shot_group in captured_frames:
                                for c_id, c_name, raw_f in shot_group:
                                    if c_id == cid:
                                        cam_burst_frames.append(raw_f)
                                        break
                            
                            if len(cam_burst_frames) > 1:
                                for b_idx, raw_f in enumerate(cam_burst_frames):
                                    self.save_result_images(RESULTS_SUBDIR_NG_RAW, raw_f, cam_name, pat_name,
                                                            confidence=file_conf, trig_name=trig_name,
                                                            burst_index=b_idx + 1,
                                                            commit_str=current_commit_str)
                            elif cam_burst_frames:
                                self.save_result_images(RESULTS_SUBDIR_NG_RAW, cam_burst_frames[0], cam_name, pat_name,
                                                        confidence=file_conf, trig_name=trig_name,
                                                        burst_index=None,
                                                        commit_str=current_commit_str)
                            else:
                                # フォールバック: raw_frame を保存
                                self.save_result_images(RESULTS_SUBDIR_NG_RAW, raw_frame, cam_name, pat_name,
                                                        confidence=file_conf, trig_name=trig_name,
                                                        burst_index=None,
                                                        commit_str=current_commit_str)
                self.append_to_csv(pat_name, cam_name, cls_name, det_cnt, res_type, conf, commit_str=current_commit_str)

                # プレビュー表示用のリサイズ & PIL.Image変換 (Tkinter非依存)
                preview_res = self.settings.data["storage"].get("preview_res", "320x240")
                try:
                    pw, ph = map(int, preview_res.split('x'))
                except Exception: pw, ph = 320, 240
                
                rgb = cv2.cvtColor(cv2.resize(frame, (pw, ph)), cv2.COLOR_BGR2RGB)
                display_frames[cid] = Image.fromarray(rgb)

            # 結果表示タイマー開始
            self.result_display_frames = display_frames
            display_time = d["inference"].get("result_display_time", 2.0)
            self.result_display_until = time.time() + display_time

        # --- 出灯 / ブザー制御 & NG履歴追加 (検査モードのみ) ---
        # ※ サイクル完了（adjust_commitによるコミット進行）の前に実行することで、
        #    履歴のコミット番号と保存画像ファイルのコミット番号の完全一致を保証する
        if mode == "inspection":
            ok_time = inference_cfg.get("ok_output_time", 0.5)
            skip_time = inference_cfg.get("skip_output_time", 0.5)
            has_ng = "NG" in results
            has_skip_only = results and all(r == "SKIP" for r in results)

            if has_ng:
                # 1つでもNGがあれば総合判定NG
                judge_errors = [f"{val[4]}: {cam_name}" for (_, cam_name), val in final_best_frames.items()
                                if val[4] in JUDGE_ERRORS]
                if judge_errors and not qr_error:
                    self.update_status(f"NG ({', '.join(judge_errors)})", COLOR_NG)
                else:
                    self.update_status(f"NG検出 ({qr_error['detail'] if qr_error else pat_name})", COLOR_NG)
                # 1回の検査トリガーで1回のみNG履歴に追加（複数カメラNG時の重複・クリック競合防止）
                self.add_history(trig_id, commit_num=current_commit_num, commit_str=current_commit_str)
                # OK/SKIP出力は確実にOFFにする
                with self._get_output_lock():
                    self._cancel_timer_locked("_ok_off_timer")
                    self._cancel_timer_locked("_skip_off_timer")
                    if self.out_ok:
                        try: self.out_ok.off()
                        except Exception: pass
                    if self.out_skip:
                        try: self.out_skip.off()
                        except Exception: pass

                # --- NG GPIO出力 & ブザー制御 ---
                self._activate_ng_output(inference_cfg)

            elif results and all(r in ("OK", "SKIP") for r in results):
                # 全てOKまたはSKIPならOKステータス（1つでもOKがあればOK色）
                status_color = COLOR_OK if "OK" in results else COLOR_BG_PANEL

                if "OK" in results:
                    self.update_status(f"OK ({pat_name})", status_color)
                    # ※ NG出力は指定時間の経過またはリセットボタン/ピン入力のみで解除するためここでは触らない
                    with self._get_output_lock():
                        self._cancel_timer_locked("_skip_off_timer")
                        if self.out_skip:
                            try: self.out_skip.off()
                            except Exception: pass
                    self._activate_ok_or_skip_output("ok", self.out_ok, ok_time)

                    self._play_ok_buzzer(inference_cfg)

                elif is_skip or has_skip_only:
                    self.update_status(f"SKIP ({pat_name})", COLOR_BG_PANEL)
                    # ※ NG出力は指定時間の経過またはリセットボタン/ピン入力のみで解除するためここでは触らない
                    with self._get_output_lock():
                        self._cancel_timer_locked("_ok_off_timer")
                        if self.out_ok:
                            try: self.out_ok.off()
                            except Exception: pass
                    self._activate_ok_or_skip_output("skip", self.out_skip, skip_time)

        # --- サイクル完了判定 ---
        # 1. パターンに設定された「必要なトリガー」を全て消化した場合
        # 2. または、ハードウェア設定されている全トリガーの順序を一周した場合 (物理的なワークの入れ替わり)
        is_cycle_complete = required_trig_ids.issubset(self.cycle_fired_trigs)
        
        # ハードウェアトリガーが1つの場合は常に完了とみなす
        if len(trig_list) <= 1:
            is_cycle_complete = True
        # 最後のトリガーを終えてインデックスが0に戻った場合も強制完了 (シーケンスの同期)
        # トリガーリストを一周したときのみ（1回目の処理で idx==0 の誤完了を防ぐ）
        elif self.cycle_trig_idx == 0 and len(self.cycle_fired_trigs) >= len(trig_list):
            is_cycle_complete = True

        if is_cycle_complete:
            self._complete_cycle()
        else:
            next_trig_id = trig_list[self.cycle_trig_idx]
            next_trig_name = self._get_trig_name(next_trig_id)
            self.logger.info(f"サイクル継続中 (進捗: {len(self.cycle_fired_trigs)}/{len(required_trig_ids)}, 次待機: {next_trig_name})")

        # 検査完了後、検査中フラグを解除してプレビュー再開
        # 検査中(busy)出力をOFF
        if self.out_busy:
            try:
                self.out_busy.off()
            except Exception:
                pass
        self.inspecting = False

    def _complete_cycle(self):
        """サイクルを完了し、次のコミット番号へ進める"""
        self.logger.info(f"--- サイクル完了 ({self.get_commit_str()}) ---")

        # elapsed_cycles を 1 ステップ（0.5 or 1.0）加算
        st_sys = self.settings.data.get("system", {})
        is_half_step = bool(st_sys.get("commit_half_step", False))
        self.elapsed_cycles += 0.5 if is_half_step else 1.0

        self.adjust_commit(1)    # ここで初めて次の番号へ
        self._reset_cycle_state()
        self.clear_trigger_queue()  # サイクル完了時に余分なトリガーを破棄
        self._prune_qr_errors()

    def _reset_cycle_state(self):
        self.cycle_active_pat_id = None
        self.cycle_is_delayed_skip = False
        self.cycle_fired_trigs.clear()
        self.cycle_trig_idx = 0
        self._cycle_required_trigs = None

    def _recover_from_inspection_error(self, trig_id, commit_num, history_len):
        """
        検査中に想定外のエラーが起きたときの処理。NGを出力し、次のトリガーから検査を続けられる状態に戻す。
        一部の処理が失敗しても、残りの処理は必ず実行する。
        commit_num / history_len: このトリガーを処理する前のコミット番号とNG履歴の件数
        """
        self.logger.exception("検査処理で想定外のエラーが発生しました")
        d = self.settings.data
        inference_cfg = d.get("inference", {})

        def _turn_off_ok_skip():
            with self._get_output_lock():
                self._cancel_timer_locked("_ok_off_timer")
                self._cancel_timer_locked("_skip_off_timer")
                for dev in (self.out_ok, self.out_skip):
                    if dev:
                        dev.off()

        commit_str = self.get_commit_str(commit_val=commit_num)

        def _record_history():
            # 判定がNGで終わった後のエラーでは、履歴を二重に追加しない
            if len(self.ng_history) == history_len:
                self.add_history(trig_id, commit_num=commit_num, commit_str=commit_str)

        def _record_csv():
            pat = d.get("patterns", {}).get(self.cycle_active_pat_id) or {}
            pat_name = pat.get("name", "").strip() or "N/A"
            self.append_to_csv(pat_name, "N/A", JUDGE_ERR_UNEXPECTED, "0", "NG", 0.0, commit_str=commit_str)

        def _advance_trigger():
            if self.commit_number != commit_num:
                # コミット番号を進めた後のエラー。二重に進めず、状態だけを初期化する
                self._reset_cycle_state()
                return
            trig_list = [t["id"] for t in d["gpio"]["triggers"]]
            if trig_id not in self.cycle_fired_trigs:
                if not trig_list or trig_list[self.cycle_trig_idx] != trig_id:
                    return  # 順序外のトリガーは数えない
                self.cycle_fired_trigs.add(trig_id)
                self.cycle_trig_idx = (self.cycle_trig_idx + 1) % len(trig_list)
            required = getattr(self, "_cycle_required_trigs", None) or set(trig_list)
            if self.cycle_trig_idx == 0 or required.issubset(self.cycle_fired_trigs):
                self._complete_cycle()

        if inference_cfg.get("mode", "inspection") == "recording":
            steps = [lambda: self.update_status("撮影処理エラー", COLOR_NG)]
        else:
            steps = [_turn_off_ok_skip,
                     lambda: self._activate_ng_output(inference_cfg),
                     lambda: self.update_status(f"NG ({JUDGE_ERR_UNEXPECTED})", COLOR_NG),
                     _record_history, _record_csv]
        steps.append(_advance_trigger)
        if self.out_busy:
            steps.append(self.out_busy.off)

        for step in steps:
            try:
                step()
            except Exception:
                self.logger.exception("検査エラーの後処理に失敗しました")
        self.inspecting = False

    def update_status(self, text, color):
        """ステータス表示とヘッダー色の更新"""
        self.lbl_status.config(text=text, fg="white" if color != COLOR_BG_PANEL else COLOR_ACCENT)
        self.header.config(bg=color)
        self.lbl_status.config(bg=color)
        self.lbl_clock.config(bg=color)
        # ヘッダー内の全ウィジェットの背景を合わせる（必要に応じて）
        for w in self.header.winfo_children():
            try:
                if not isinstance(w, tk.Button): # ボタンの色は変えない
                    w.config(bg=color)
            except: pass

    def add_history(self, trig_id, commit_num=None, commit_str=None):
        now = datetime.datetime.now()
        t_str = now.strftime("%m/%d %H:%M:%S")
        c_num = commit_num if commit_num is not None else self.commit_number
        c_str = commit_str if commit_str is not None else self.get_commit_str(commit_val=c_num)
        # 'time' を記録しておくことで、同一コミット番号でも今回のセッションの画像のみ特定できる
        self.ng_history.append({"commit": c_num, "commit_str": c_str, "trigger": trig_id, "time": now})
        # Listbox操作はメインスレッド経由で実行（Tkinterスレッドセーフ対応）
        self.root.after(0, lambda: self.lb_history.insert(0, f"[{t_str}] #{c_str} NG"))

    def clear_trigger_queue(self):
        """トリガーキューに溜まっているイベントをすべて破棄する"""
        while not self.trigger_queue.empty():
            try:
                self.trigger_queue.get_nowait()
            except queue.Empty:
                break

    def _main_logic_loop(self):
        import time
        while self.running:
            try:
                trig_id = self.trigger_queue.get(timeout=1.0)
            except queue.Empty:
                continue

            commit_num, history_len = self.commit_number, len(self.ng_history)
            try:
                # 設定画面が開いている間はトリガーを無視して検査をスキップする
                if self.settings_open:
                    trig_name = self._get_trig_name(trig_id)
                    self.logger.warning(
                        f"設定画面表示中にトリガーを受信しました（受信={trig_name}）。検査をスキップします。"
                    )
                    continue

                # デバウンス（最小トリガー間隔）保護チェック
                d = self.settings.data
                debounce_sec = float(d.get("inference", {}).get("trigger_debounce_sec", 0.0))
                now_t = time.time()
                time_diff = now_t - self.last_trigger_time

                if self.last_trigger_time > 0 and time_diff < debounce_sec:
                    trig_name = self._get_trig_name(trig_id)
                    self.logger.warning(
                        f"二重トリガーを破棄しました（デバウンス保護: {time_diff:.2f}s < {debounce_sec:.2f}s, 受信={trig_name}）"
                    )
                    continue

                # 現在判定処理中の場合の重複トリガーガード
                if self.inspecting:
                    trig_name = self._get_trig_name(trig_id)
                    self.logger.warning(
                        f"検査処理中に重複トリガーを受信しました（受信={trig_name}）。破棄します。"
                    )
                    continue

                self.last_trigger_time = now_t
                self.process_inspection(trig_id)

                # --- キューフラッシュ（余剰トリガー破棄）---
                # ハーフステップモードでは、1つのコミット番号に対して同じトリガーが
                # 2回入ることがある（ドアライン対応）ため、サイクル未完了の場合は
                # キューを破棄しない（次のトリガーを待つ）。
                # サイクルが完了した場合のみ余剰トリガーを破棄する。
                if not self.trigger_queue.empty():
                    cycle_just_completed = (self.cycle_active_pat_id is None and len(self.cycle_fired_trigs) == 0)
                    if cycle_just_completed:
                        # サイクル完了直後: 余剰なチャタリングトリガーのみ破棄
                        self.logger.info("サイクル完了後の余剰トリガーをスキップします")
                        while not self.trigger_queue.empty():
                            try:
                                self.trigger_queue.get_nowait()
                            except queue.Empty:
                                break
                    # サイクル継続中: キューを破棄せず次のトリガーを処理する
                # ----------------------------------
            except Exception:
                # ここで捕捉しないと検査スレッドが終了し、以降のトリガーに一切反応しなくなる
                self._recover_from_inspection_error(trig_id, commit_num, history_len)
