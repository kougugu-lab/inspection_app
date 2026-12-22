#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qr_reader.py - QRコードの読取・パターン名称との照合・QR画像の一括出力

読取処理は「作業指示プロジェクション」の qr_reader.py をもとにしている。
"""

import logging
import time
import unicodedata
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

try:
    from pyzbar import pyzbar
    HAS_PYZBAR = True
except Exception:
    # 未インストール(ImportError)のほか、zbar本体(DLL/so)が無い場合もOpenCVで続行する
    HAS_PYZBAR = False

INVALID_FILENAME_CHARS = '<>:"/\\|?*'
DEFAULT_ROI = (0.15, 0.15, 0.85, 0.85)


# ---------------------------------------------------------------------------
# 名称の照合
# ---------------------------------------------------------------------------
def normalize_name(text):
    """照合用に前後の空白と全角/半角の違いを取り除く（大文字/小文字は区別する）"""
    return unicodedata.normalize("NFKC", str(text or "")).strip()


def find_pattern_by_name(settings_data, text):
    """QRの内容と名称が一致するパターンIDを返す。なければ None"""
    key = normalize_name(text)
    if not key:
        return None
    patterns = settings_data.get("patterns", {})
    for pid in settings_data.get("pattern_order", []):
        if normalize_name(patterns.get(pid, {}).get("name", "")) == key:
            return pid
    return None


def validate_pattern_names(names):
    """QR方式で使うパターン名称を検証し、問題があればメッセージを返す（正常なら None）"""
    seen = {}
    for name in names:
        key = normalize_name(name)
        if not key:
            return "名称が空のパターンがあります。有効な名前を入力してください。"
        bad = sorted({c for c in str(name) if c in INVALID_FILENAME_CHARS or ord(c) < 32})
        if bad:
            shown = " ".join(c if ord(c) >= 32 else "(制御文字)" for c in bad)
            return f"パターン「{name}」の名称に、ファイル名として使用できない文字が含まれています:\n{shown}"
        if str(name).strip().endswith("."):
            return f"パターン「{name}」の名称の末尾に「.」は使用できません。"
        # Windowsでは大文字/小文字だけが違うファイル名は同じファイルになるため、重複として扱う
        fold = key.casefold()
        if fold in seen:
            return (f"パターン名称が重複しています: 「{seen[fold]}」と「{name}」\n"
                    "QRコードで判別するため、異なる名称にしてください。\n"
                    "（全角/半角、大文字/小文字だけの違いも重複になります）")
        seen[fold] = name
    return None


# ---------------------------------------------------------------------------
# 読取
# ---------------------------------------------------------------------------
class QRReader:
    """指定範囲(ROI)内のQRコードを、多段階の画像補正をかけながら読み取る"""

    def __init__(self):
        self.detector = cv2.QRCodeDetector()

    def read_qr(self, frame, roi=None, deadline=None):
        """
        QRコードを読み取る。中心が roi の内側にあるQRだけを採用する。

        roi: [x1, y1, x2, y2]（画像に対する比率 0.0〜1.0）
        deadline: time.monotonic() 基準の打ち切り時刻。None なら全段階を試す
        戻り値: (読取文字列 or None, 輪郭座標(画像全体の座標系) or None)
        """
        if frame is None or frame.size == 0:
            return None, None

        h, w = frame.shape[:2]
        rx1, ry1, rx2, ry2 = roi if roi and len(roi) == 4 else (0.0, 0.0, 1.0, 1.0)
        x1 = max(0, min(w - 1, int(min(rx1, rx2) * w)))
        y1 = max(0, min(h - 1, int(min(ry1, ry2) * h)))
        x2 = max(x1 + 1, min(w, int(max(rx1, rx2) * w)))
        y2 = max(y1 + 1, min(h, int(max(ry1, ry2) * h)))

        def in_roi(pts):
            cx, cy = pts.mean(axis=0)
            return x1 <= cx <= x2 and y1 <= cy <= y2

        # 範囲から少しはみ出したQRも読めるよう、30%広げた領域 → 指定範囲 → 全体の順に試す
        mx, my = int((x2 - x1) * 0.30), int((y2 - y1) * 0.30)
        areas = []
        for area in (
            (max(0, x1 - mx), max(0, y1 - my), min(w, x2 + mx), min(h, y2 + my)),
            (x1, y1, x2, y2),
            (0, 0, w, h),
        ):
            if area not in areas:
                areas.append(area)

        for ax1, ay1, ax2, ay2 in areas:
            crop = frame[ay1:ay2, ax1:ax2]
            if crop.shape[0] < 10 or crop.shape[1] < 10:
                continue
            for image, scale, pad in self._variants(crop):
                for text, pts in self._decode(image):
                    pts = (pts - pad) / scale + (ax1, ay1)
                    if in_roi(pts):
                        return text, pts
                if deadline is not None and time.monotonic() >= deadline:
                    return None, None
        return None, None

    @staticmethod
    def _variants(crop):
        """補正画像を軽い順に生成する。(画像, 拡大率, 余白px)"""
        yield crop, 1.0, 0

        # 余白(クワイエットゾーン)不足の対策
        pad = 16
        yield cv2.copyMakeBorder(crop, pad, pad, pad, pad, cv2.BORDER_CONSTANT,
                                 value=(255, 255, 255)), 1.0, pad

        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
        yield gray, 1.0, 0

        # 液晶画面のモアレ除去 → 局所コントラスト補正
        median = cv2.medianBlur(gray, 3)
        yield median, 1.0, 0
        enhanced = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(median)
        yield enhanced, 1.0, 0

        # 大津の二値化（通常 / 白黒反転）
        blurred = cv2.GaussianBlur(enhanced, (3, 3), 0)
        for mode in (cv2.THRESH_BINARY, cv2.THRESH_BINARY_INV):
            yield cv2.threshold(blurred, 0, 255, mode + cv2.THRESH_OTSU)[1], 1.0, 0

        # 適応的二値化（照明ムラ対策）
        yield cv2.adaptiveThreshold(enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                    cv2.THRESH_BINARY, 25, 5), 1.0, 0
        yield cv2.adaptiveThreshold(enhanced, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                    cv2.THRESH_BINARY, 35, 10), 1.0, 0

        # 小さいQRの拡大
        if min(gray.shape[:2]) < 350:
            up = cv2.resize(enhanced, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
            yield cv2.adaptiveThreshold(up, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                        cv2.THRESH_BINARY, 31, 5), 2.0, 0
            yield cv2.threshold(up, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1], 2.0, 0

        # ガンマ補正（白飛び / 黒つぶれ対策）
        for gamma in (1.8, 0.5):
            table = (((np.arange(256) / 255.0) ** (1.0 / gamma)) * 255).astype("uint8")
            yield cv2.threshold(cv2.LUT(enhanced, table), 0, 255,
                                cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1], 1.0, 0

    def _decode(self, image):
        """
        1枚の画像から (文字列, 輪郭座標) を順に返す。
        英数字は高速で読取に強いpyzbarを優先する。日本語はpyzbarが文字コードを
        誤認することがあるため、OpenCVでも読めた場合はそちらを先に返す。
        """
        non_ascii = []
        if HAS_PYZBAR:
            try:
                codes = pyzbar.decode(image, symbols=[pyzbar.ZBarSymbol.QRCODE])
            except Exception as e:
                logger.debug(f"pyzbar読取エラー: {e}")
                codes = []
            for code in codes:
                text = self._bytes_to_text(code.data)
                if text:
                    pts = np.array([[p.x, p.y] for p in code.polygon], dtype=np.float32)
                    if len(pts) < 4:
                        r = code.rect
                        pts = np.array([[r.left, r.top], [r.left + r.width, r.top],
                                        [r.left + r.width, r.top + r.height],
                                        [r.left, r.top + r.height]], dtype=np.float32)
                    if text.isascii():
                        yield text, pts
                    else:
                        non_ascii.append((text, pts))

        try:
            data, points, _ = self.detector.detectAndDecode(image)
        except Exception as e:
            # Shift-JISのQRなど、UTF-8として扱えない場合もここに来る
            logger.debug(f"OpenCV読取エラー: {e}")
            data, points = "", None
        if data and data.strip() and points is not None and len(points) > 0:
            yield data.strip(), np.array(points, dtype=np.float32).reshape(-1, 2)
        yield from non_ascii

    @staticmethod
    def _bytes_to_text(data):
        """
        zbarの読取結果を文字列にする。
        zbarはUTF-8で書かれた日本語QRをShift-JIS等と誤認して文字化けさせることがあるため、
        元のバイト列に戻してUTF-8として読める場合は、そちらを正しい内容とみなす。
        """
        text = data.decode("utf-8", errors="replace").strip()
        if text.isascii():
            return text
        for enc in ("cp932", "latin-1", "big5"):
            try:
                return text.encode(enc).decode("utf-8").strip()
            except UnicodeError:
                continue
        return text


# ---------------------------------------------------------------------------
# QR画像の出力
# ---------------------------------------------------------------------------
def make_qr_image(text, module_px=12, quiet_modules=4):
    """文字列からQRコード画像（グレースケール・余白付き）を作る"""
    params = cv2.QRCodeEncoder_Params()
    params.correction_level = cv2.QRCodeEncoder_CORRECT_LEVEL_M
    qr = cv2.QRCodeEncoder_create(params).encode(text)
    # エンコーダが付ける余白の幅に依存しないよう、一度切り落としてから付け直す
    ys, xs = np.where(qr < 128)
    qr = qr[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    qr = cv2.copyMakeBorder(qr, *([quiet_modules] * 4), cv2.BORDER_CONSTANT, value=255)
    return cv2.resize(qr, None, fx=module_px, fy=module_px, interpolation=cv2.INTER_NEAREST)


def export_qr_images(names, folder):
    """
    名称ごとにQR画像を「名称.png」で出力する（同名ファイルは上書き）。
    出力したファイルを読み戻し、名称と一致することを確認する。
    戻り値: (成功した名称のリスト, [(名称, エラー内容), ...])
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    reader = QRReader()
    done, failed = [], []
    for name in names:
        name = str(name).strip()
        try:
            path = folder / f"{name}.png"
            Image.fromarray(make_qr_image(name)).save(path)
            with Image.open(path) as im:
                text, _ = reader.read_qr(np.array(im.convert("L")))
            if normalize_name(text) != normalize_name(name):
                raise ValueError(f"読み戻した内容が一致しません（{text}）")
            done.append(name)
        except Exception as e:
            failed.append((name, str(e)))
    return done, failed
