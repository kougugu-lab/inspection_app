#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
commit_ocr.py - 生産情報に印字されたコミット番号（4桁）の文字認識（OCR）

前処理・後処理は 06P_label（main_inspection_system_zoom_1211.py）のコミット番号部分に合わせている。
- 前処理: グレー化 → 大津の二値化 → 黒が多ければ反転（白地に黒文字）→ 白の余白20px
  06P_label と異なり、余白を付ける前に文字のある部分だけに切り詰め、1行モード（--psm 7）で読む。
  06P_label は読取範囲を文字ぎりぎりに設定して --psm 8（1単語）で読んでいるが、
  範囲に余白が多いと --psm 8 では読めないことを確認したため（範囲を広めに取っても読めるようにする）。
- 後処理: 数字を1文字ずつ信頼度付きで集め、5文字以上なら信頼度の低い順に除いて4文字にする
06P_label と異なり、4桁そろわない読取と 0000 は読取失敗とする（コミット番号は 0001〜9999 の4桁）。

pytesseract / Tesseract 本体が無い環境でも、このモジュールの読込自体は失敗しない。
"""

import logging
import os
import shutil

import cv2
import numpy as np

logger = logging.getLogger(__name__)

try:
    import pytesseract
    HAS_PYTESSERACT = True
except Exception:
    pytesseract = None
    HAS_PYTESSERACT = False

COMMIT_DIGITS = 4
DEFAULT_COMMIT_ROI = [0.15, 0.70, 0.85, 0.95]
DEFAULT_LANG = "eng"
INSTALL_HINT = (
    "Tesseract をインストールしてください。\n"
    "Linux / ラズパイ:\n"
    "  sudo apt install -y tesseract-ocr\n"
    "  python3 -m pip install --break-system-packages pytesseract\n"
    "Windows: Tesseract-OCR をインストールし、pip install pytesseract"
)

_WINDOWS_TESSERACT = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
_availability_cache = {}


def _ensure_tesseract_cmd():
    """PATH に tesseract が無い Windows では、標準のインストール先を使う"""
    if pytesseract is None:
        return
    if shutil.which("tesseract") is None and os.path.exists(_WINDOWS_TESSERACT):
        pytesseract.pytesseract.tesseract_cmd = _WINDOWS_TESSERACT


def _tessdata_option(tessdata_dir):
    """--tessdata-dir の指定。Windows の pytesseract は引用符をそのまま渡すため、空白が無ければ付けない"""
    if not tessdata_dir:
        return ""
    path = str(tessdata_dir).rstrip("\\/")
    if os.name == "nt":
        path = path.replace("\\", "/")
    return f'--tessdata-dir "{path}"' if " " in path else f"--tessdata-dir {path}"


def _tess_config(tessdata_dir):
    base = "--oem 1 --psm 7 -c tessedit_char_whitelist=0123456789"
    opt = _tessdata_option(tessdata_dir)
    return f"{opt} {base}" if opt else base


def check_available(lang=DEFAULT_LANG, tessdata_dir=""):
    """
    OCRを使えるか調べる。戻り値: (使えるか, 使えないときの理由)
    結果は言語・フォルダごとに覚えておく（毎回 tesseract を起動しない）。
    """
    key = (lang or DEFAULT_LANG, tessdata_dir or "")
    if key in _availability_cache:
        return _availability_cache[key]
    if not HAS_PYTESSERACT:
        result = (False, "pytesseract がインストールされていません。")
    else:
        try:
            _ensure_tesseract_cmd()
            pytesseract.get_tesseract_version()
            cfg = _tessdata_option(tessdata_dir)
            langs = pytesseract.get_languages(config=cfg)
            if key[0] not in langs:
                where = tessdata_dir or "標準のフォルダ"
                result = (False, f"言語データ「{key[0]}」が {where} にありません（あるもの: {', '.join(langs) or 'なし'}）。")
            else:
                result = (True, "")
        except Exception as e:
            result = (False, f"Tesseract 本体を起動できません（{e}）。")
    _availability_cache[key] = result
    return result


def clear_availability_cache():
    _availability_cache.clear()


def crop_roi(frame, roi):
    """比率の範囲 [x1, y1, x2, y2] で切り出す。範囲が不正なら None"""
    if frame is None or frame.size == 0 or not roi or len(roi) != 4:
        return None
    h, w = frame.shape[:2]
    rx1, ry1, rx2, ry2 = roi
    x1 = max(0, min(w - 1, int(min(rx1, rx2) * w)))
    y1 = max(0, min(h - 1, int(min(ry1, ry2) * h)))
    x2 = max(x1 + 1, min(w, int(max(rx1, rx2) * w)))
    y2 = max(y1 + 1, min(h, int(max(ry1, ry2) * h)))
    crop = frame[y1:y2, x1:x2]
    if crop.shape[0] < 5 or crop.shape[1] < 5:
        return None
    return crop


def preprocess(img):
    """06P_label の commit 用前処理: 二値化して白地に黒文字にし、白い余白を付ける"""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    num_white = cv2.countNonZero(binary)
    num_black = binary.size - num_white
    if num_black > num_white:
        binary = cv2.bitwise_not(binary)
    # 文字（黒）のある部分だけに切り詰める
    coords = cv2.findNonZero(cv2.bitwise_not(binary))
    if coords is not None:
        x, y, w, h = cv2.boundingRect(coords)
        binary = binary[y:y + h, x:x + w]
    margin = 20
    return cv2.copyMakeBorder(binary, margin, margin, margin, margin,
                              cv2.BORDER_CONSTANT, value=255)


def pick_digits(texts, confs, digits=COMMIT_DIGITS):
    """
    Tesseract の単語ごとの結果から数字を集め、信頼度の低いものから除いて digits 文字にする。
    戻り値: (番号 or None, 平均信頼度(0〜100), 生文字)
    """
    found = []
    raw_parts = []
    for text, conf in zip(texts, confs):
        text = str(text).strip()
        try:
            conf = float(conf)
        except (TypeError, ValueError):
            conf = -1.0
        if not text or conf < 0:
            continue
        raw_parts.append(text)
        for ch in text:
            if ch.isdigit():
                found.append({"char": ch, "conf": conf})
    raw = " ".join(raw_parts)
    while len(found) > digits:
        # 06P_label と同じく、信頼度が最も低い文字（同値なら先頭側）を除く
        low = min(d["conf"] for d in found)
        idx = next(i for i, d in enumerate(found) if d["conf"] == low)
        found.pop(idx)
    if len(found) != digits:
        return None, 0.0, raw
    value = int("".join(d["char"] for d in found))
    conf = sum(d["conf"] for d in found) / len(found)
    if value <= 0:
        return None, conf, raw
    return value, conf, raw


def read_commit(frame, roi, lang=DEFAULT_LANG, tessdata_dir=""):
    """
    画像の指定範囲からコミット番号を読む。
    戻り値: (番号 or None, 平均信頼度(0〜100), 生文字, エラー内容 or "")
    OCRが使えないときも例外にせず、エラー内容を返す。
    """
    ok, reason = check_available(lang, tessdata_dir)
    if not ok:
        return None, 0.0, "", reason
    crop = crop_roi(frame, roi)
    if crop is None:
        return None, 0.0, "", "読取範囲が正しくありません。"
    try:
        processed = preprocess(crop)
        data = pytesseract.image_to_data(processed, lang=lang or DEFAULT_LANG,
                                         config=_tess_config(tessdata_dir),
                                         output_type=pytesseract.Output.DICT)
    except Exception as e:
        logger.error(f"コミット番号のOCRでエラー: {e}")
        return None, 0.0, "", f"OCRエラー: {e}"
    value, conf, raw = pick_digits(data.get("text", []), data.get("conf", []))
    return value, conf, raw, ""


def format_test_result(value, conf, raw, error=""):
    """読取テストの表示（共通要件 5-ROI の統一形式）。戻り値: (1行目, 2行目, OKか)"""
    if error:
        return "読取NG", error, False
    line2 = f"信頼度: {conf:.1f}% | 生文字: '{raw}'"
    if value is None:
        return "読取NG", line2, False
    return f"読取OK: {value:04d}", line2, True
