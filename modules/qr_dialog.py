#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qr_dialog.py - QR読取カメラの範囲設定・読取テスト / QRからの名称取得ダイアログ
"""

import threading
import time
import tkinter as tk

import cv2
from PIL import Image, ImageTk

from .constants import (
    COLOR_BG_MAIN, COLOR_BG_PANEL, COLOR_TEXT_SUB, COLOR_ACCENT, COLOR_OK, COLOR_NG,
    COLOR_WARNING, FONT_NORMAL, FONT_BOLD,
)
from .hardware import QRCamera
from .qr_reader import QRReader, DEFAULT_ROI
from . import commit_ocr
from .widgets import configure_modal_toplevel, release_modal_toplevel

DECODE_INTERVAL_SEC = 0.25  # 読取処理の間隔（CPU負荷の抑制）
OCR_INTERVAL_SEC = 0.5      # コミット番号の読取テストの間隔
QR_ROI_COLOR = "#ff2222"
COMMIT_ROI_COLOR = "#4FC3F7"
MIN_ROI_SIZE = 0.05         # これより小さいドラッグは誤操作とみなす


class QRCameraDialog(tk.Toplevel):
    """
    on_roi を渡すと範囲設定モード（ドラッグで範囲を指定し「範囲を適用」で確定）、
    on_text を渡すと取得モード（読み取れた時点で内容を渡して閉じる）になる。
    commit_cfg を渡すと（範囲設定モードのみ）、コミット番号の読取範囲も指定でき、OCRの読取テストも行う。
    確定時は on_roi(QR範囲) に加えて on_commit_roi(コミット範囲) を呼ぶ。
    """

    def __init__(self, parent, cam_cfg, capture_res, roi, on_roi=None, on_text=None,
                 commit_cfg=None, on_commit_roi=None):
        super().__init__(parent)
        self._parent = parent
        self._on_roi = on_roi
        self._on_text = on_text
        self.roi = list(roi) if roi and len(roi) == 4 else list(DEFAULT_ROI)
        self._commit_cfg = commit_cfg if (on_roi and commit_cfg is not None) else None
        self._on_commit_roi = on_commit_roi
        c_roi = (self._commit_cfg or {}).get("roi")
        self.commit_roi = list(c_roi) if c_roi and len(c_roi) == 4 else list(commit_ocr.DEFAULT_COMMIT_ROI)
        self.v_target = tk.StringVar(value="qr")   # ドラッグで指定する範囲（qr / commit）

        self.title("QRから名称を取得" if on_text else "QR読取範囲の設定・読取テスト")
        self.geometry("960x720")
        self.configure(bg=COLOR_BG_MAIN)

        self.lbl_result = tk.Label(self, text="カメラを起動しています...", font=FONT_BOLD, anchor="w",
                                   bg=COLOR_BG_PANEL, fg=COLOR_WARNING, padx=12, pady=8)
        self.lbl_result.pack(fill=tk.X)
        guide = ("赤枠の中にQRコードを映してください。読み取ると自動で名称に入力します。" if on_text
                 else "映像上をマウスでドラッグして読取範囲を指定してください（赤枠 = 現在の範囲）。")
        if self._commit_cfg is not None:
            self.title("QR・コミット番号の読取範囲の設定・読取テスト")
            self.lbl_commit = tk.Label(self, text="コミット番号: 読取待機中", font=FONT_BOLD, anchor="w",
                                       bg=COLOR_BG_PANEL, fg=COLOR_WARNING, padx=12, pady=4)
            self.lbl_commit.pack(fill=tk.X)
            self.lbl_commit_detail = tk.Label(self, text="", font=FONT_NORMAL, anchor="w",
                                              bg=COLOR_BG_PANEL, fg=COLOR_TEXT_SUB, padx=12)
            self.lbl_commit_detail.pack(fill=tk.X)
            guide = ("映像上をマウスでドラッグして読取範囲を指定してください"
                     "（赤枠 = QR、青枠 = コミット番号。どちらを指定するかは上の切替で選びます）。")
            sel = tk.Frame(self, bg=COLOR_BG_MAIN)
            sel.pack(fill=tk.X, padx=12, pady=(4, 0))
            tk.Label(sel, text="ドラッグで指定する範囲:", font=FONT_NORMAL, bg=COLOR_BG_MAIN,
                     fg=COLOR_TEXT_SUB).pack(side=tk.LEFT)
            for val, text, color in (("qr", "QR（赤枠）", QR_ROI_COLOR), ("commit", "コミット番号（青枠）", COMMIT_ROI_COLOR)):
                tk.Radiobutton(sel, text=text, value=val, variable=self.v_target, font=FONT_BOLD,
                               bg=COLOR_BG_MAIN, fg=color, selectcolor=COLOR_BG_PANEL,
                               activebackground=COLOR_BG_MAIN, activeforeground=color).pack(side=tk.LEFT, padx=8)
        tk.Label(self, text=guide, font=FONT_NORMAL, anchor="w", wraplength=920, justify=tk.LEFT,
                 bg=COLOR_BG_MAIN, fg=COLOR_TEXT_SUB, padx=12).pack(fill=tk.X, pady=4)

        btn_f = tk.Frame(self, bg=COLOR_BG_MAIN)
        btn_f.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=10)
        tk.Button(btn_f, text="閉じる" if on_text else "キャンセル", font=FONT_BOLD, bg="#546E7A",
                  fg="white", relief="flat", width=10, command=self.close).pack(side=tk.RIGHT, padx=5)
        if on_roi:
            tk.Button(btn_f, text="範囲を適用", font=FONT_BOLD, bg=COLOR_ACCENT, fg="black",
                      relief="flat", width=12, command=self._apply_roi).pack(side=tk.RIGHT, padx=5)

        self.canvas = tk.Canvas(self, bg="black", highlightthickness=0,
                                cursor="crosshair" if on_roi else "")
        self.canvas.pack(fill=tk.BOTH, expand=True, padx=12)
        if on_roi:
            self.canvas.bind("<Button-1>", self._on_press)
            self.canvas.bind("<B1-Motion>", self._on_drag)
            self.canvas.bind("<ButtonRelease-1>", self._on_release)

        self._drag = None        # ドラッグ中の (開始x, 開始y, 現在x, 現在y)
        self._geometry = None    # キャンバス上の映像の (左, 上, 幅, 高さ)
        self._photo = None

        # カメラの起動・取得・読取は別スレッドで行い、画面が固まらないようにする
        self._state = {"error": None, "frame": None, "text": None, "pts": None, "commit": None}
        self._stop = threading.Event()
        self._camera = QRCamera(cam_cfg, capture_res)
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

        self.protocol("WM_DELETE_WINDOW", self.close)
        configure_modal_toplevel(self, parent)
        self._render()

    # ---- 取得・読取（別スレッド） ----
    def _capture_loop(self):
        try:
            if not self._camera.open():
                self._state["error"] = f"カメラ（インデックス {self._camera.index}）を開けませんでした"
                return
            reader = QRReader()
            last_decode = 0.0
            last_ocr = 0.0
            while not self._stop.is_set():
                frame = self._camera.read()
                if frame is None:
                    self._state["error"] = "カメラから映像を取得できません"
                    time.sleep(0.1)
                    continue
                self._state["error"] = None
                now = time.monotonic()
                if now - last_decode >= DECODE_INTERVAL_SEC:
                    text, pts = reader.read_qr(frame, self.roi, deadline=now + DECODE_INTERVAL_SEC)
                    self._state["text"], self._state["pts"] = text, pts
                    last_decode = time.monotonic()
                if self._commit_cfg is not None and time.monotonic() - last_ocr >= OCR_INTERVAL_SEC:
                    cfg = self._commit_cfg
                    self._state["commit"] = commit_ocr.read_commit(
                        frame, self.commit_roi, cfg.get("lang", "eng"), cfg.get("tessdata_dir", ""))
                    last_ocr = time.monotonic()
                self._state["frame"] = frame
        except Exception as e:
            self._state["error"] = f"QR読取カメラエラー: {e}"
        finally:
            self._camera.close()

    # ---- 描画（画面側） ----
    def _render(self):
        if not self.winfo_exists() or self._stop.is_set():
            return
        error, frame = self._state["error"], self._state["frame"]
        text, pts = self._state["text"], self._state["pts"]

        if error:
            self.lbl_result.config(text=error, fg=COLOR_NG)
        elif frame is not None:
            if text:
                self.lbl_result.config(text=f"読取OK: {text}", fg=COLOR_OK)
            else:
                self.lbl_result.config(text="読取待機中 / 未検出", fg=COLOR_WARNING)
            self._draw(frame, pts)
        if self._commit_cfg is not None and self._state["commit"] is not None:
            line1, line2, ok = commit_ocr.format_test_result(*self._state["commit"])
            self.lbl_commit.config(text=f"コミット番号: {line1}", fg=COLOR_OK if ok else COLOR_NG)
            self.lbl_commit_detail.config(text=line2)

        if text and self._on_text:
            self.close()
            self._on_text(text)
            return
        self.after(80, self._render)

    def _draw(self, frame, pts):
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 10 or ch < 10:
            return
        h, w = frame.shape[:2]
        scale = min(cw / w, ch / h)
        dw, dh = max(1, int(w * scale)), max(1, int(h * scale))
        ox, oy = (cw - dw) // 2, (ch - dh) // 2
        self._geometry = (ox, oy, dw, dh)

        rgb = cv2.cvtColor(cv2.resize(frame, (dw, dh)), cv2.COLOR_BGR2RGB)
        self._photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.canvas.delete("all")
        self.canvas.create_image(ox, oy, image=self._photo, anchor="nw")

        x1, y1, x2, y2 = self.roi
        self.canvas.create_rectangle(ox + x1 * dw, oy + y1 * dh, ox + x2 * dw, oy + y2 * dh,
                                     outline=QR_ROI_COLOR, width=2)
        if self._commit_cfg is not None:
            x1, y1, x2, y2 = self.commit_roi
            self.canvas.create_rectangle(ox + x1 * dw, oy + y1 * dh, ox + x2 * dw, oy + y2 * dh,
                                         outline=COMMIT_ROI_COLOR, width=2)
            self.canvas.create_text(ox + x1 * dw + 4, oy + y1 * dh - 2, text="コミット", anchor="sw",
                                    fill=COMMIT_ROI_COLOR, font=FONT_NORMAL)
        if pts is not None:
            coords = [v for p in pts for v in (ox + p[0] * scale, oy + p[1] * scale)]
            self.canvas.create_polygon(coords, outline="#00E676", fill="", width=3)
        if self._drag:
            self.canvas.create_rectangle(*self._drag, outline="#ffeb3b", width=2, dash=(4, 4))

    # ---- 範囲指定 ----
    def _on_press(self, e):
        self._drag = (e.x, e.y, e.x, e.y)

    def _on_drag(self, e):
        if self._drag:
            self._drag = (*self._drag[:2], e.x, e.y)

    def _on_release(self, e):
        drag, self._drag = self._drag, None
        if not drag or not self._geometry:
            return
        ox, oy, dw, dh = self._geometry
        xs = sorted(min(1.0, max(0.0, (x - ox) / dw)) for x in (drag[0], e.x))
        ys = sorted(min(1.0, max(0.0, (y - oy) / dh)) for y in (drag[1], e.y))
        if xs[1] - xs[0] >= MIN_ROI_SIZE and ys[1] - ys[0] >= MIN_ROI_SIZE:
            new = [round(v, 4) for v in (xs[0], ys[0], xs[1], ys[1])]
            if self._commit_cfg is not None and self.v_target.get() == "commit":
                self.commit_roi = new
            else:
                self.roi = new

    def _apply_roi(self):
        roi, commit_roi = self.roi, self.commit_roi
        self.close()
        self._on_roi(roi)
        if self._commit_cfg is not None and self._on_commit_roi:
            self._on_commit_roi(commit_roi)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2.0)
        release_modal_toplevel(self)
        self.destroy()
        # 設定画面のモーダル状態を戻す
        try:
            self._parent.grab_set()
        except tk.TclError:
            pass
