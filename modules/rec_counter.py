#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rec_counter.py - 撮影モードで集まった画像の枚数集計（仕様×カメラ×トリガーごと）
"""

import os
import threading

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


def rec_folder_name(pattern_name, camera_name, trig_name):
    """撮影モード(REC)の画像を保存するサブフォルダ名"""
    name = f"{pattern_name}_{camera_name}_{trig_name}"
    return "".join(c for c in name if c not in '<>:"/\\|?*')


class RecCounter:
    """
    RECサブフォルダごとの画像枚数を保持する（スレッド安全）。
    ファイル名の集合で持つため、同名の上書き保存や、集計中に保存された画像を二重に数えない。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._files = {}        # {サブフォルダ名: {ファイル名}}
        self._changes = None    # 集計中に起きた保存・削除 [(フォルダ名, ファイル名, 保存ならTrue)]。集計中以外は None
        self._scan_id = 0
        self.ready = False      # 1回以上集計が終わったか

    def scan(self, rec_dir):
        """フォルダを数え直す。途中で新しい集計が始まった場合は結果を捨てて False を返す"""
        with self._lock:
            self._scan_id += 1
            scan_id = self._scan_id
            self._changes = []

        files = {}
        if os.path.isdir(rec_dir):
            with os.scandir(rec_dir) as folders:
                for folder in folders:
                    if folder.is_dir():
                        with os.scandir(folder.path) as entries:
                            files[folder.name] = {e.name for e in entries
                                                  if e.name.lower().endswith(IMAGE_SUFFIXES)}

        with self._lock:
            if scan_id != self._scan_id:
                return False
            self._files = files
            for change in self._changes:
                self._apply(*change)
            self._changes = None
            self.ready = True
        return True

    def _apply(self, folder, filename, is_added):
        names = self._files.setdefault(folder, set())
        if is_added:
            names.add(filename)
        else:
            names.discard(filename)

    def _change(self, folder, filename, is_added):
        with self._lock:
            self._apply(folder, filename, is_added)
            if self._changes is not None:
                self._changes.append((folder, filename, is_added))

    def add(self, folder, filename):
        """画像の保存に成功したときに呼ぶ"""
        self._change(folder, filename, True)

    def discard(self, folder, filename):
        """画像を削除したときに呼ぶ"""
        self._change(folder, filename, False)

    def counts(self):
        """{サブフォルダ名: 枚数}"""
        with self._lock:
            return {folder: len(names) for folder, names in self._files.items()}


def expected_targets(settings_data):
    """
    現在の設定で、撮影モードの画像が保存される組み合わせを {サブフォルダ名: 表示名} で返す。
    まだ1枚もない仕様を 0枚 として表示するために使う。
    """
    storage = settings_data.get("storage", {})
    if storage.get("res_record") == "保存しない":
        return {}
    saves_skip = storage.get("res_record_skip", "") != "保存しない"
    is_half_step = bool(settings_data.get("system", {}).get("commit_half_step", False))
    triggers = settings_data["gpio"]["triggers"]
    cameras = settings_data["cameras"]
    patterns = settings_data["patterns"]
    order = [p for p in settings_data.get("pattern_order", []) if p in patterns]
    order += [p for p in patterns if p not in order]

    def has_conditions(stage, cam_id):
        keys = ("conditions_fr", "conditions_rr") if is_half_step else ("conditions",)
        for key in keys:
            cond = stage.get(key)
            if cond is None:
                cond = stage.get("conditions", [])
            if cond if isinstance(cond, list) else cond.get(str(cam_id)):
                return True
        return False

    targets = {}
    for pat_id in order:
        pat = patterns[pat_id]
        pat_name = pat.get("name", "").strip() or str(pat_id)
        stages = pat.get("stages", {})
        # 必要なトリガーが済むとサイクルが完了し、それより後ろのトリガーでは撮影されない
        required = [i for i, t in enumerate(triggers) if stages.get(t["id"], {}).get("conditions")]
        last_idx = max(required, default=0)
        for i, trig in enumerate(triggers):
            for cam in cameras:
                if not (has_conditions(stages.get(trig["id"], {}), cam["id"]) or (saves_skip and i <= last_idx)):
                    continue
                cam_name = (cam.get("name", "") or "").strip() or str(cam["id"])
                trig_name = trig["name"].strip()
                targets[rec_folder_name(pat_name, cam_name, trig_name)] = f"{pat_name} / {cam_name} / {trig_name}"
    return targets


def build_rows(counts, targets):
    """
    表示用の行 [(枚数, 表示名)] を少ない順で返す。
    戻り値: (現在の設定にある組み合わせ, 設定にないフォルダ ※空のフォルダは除く)
    """
    rows = sorted(((counts.get(folder, 0), label) for folder, label in targets.items()), key=lambda r: r[0])
    others = sorted((n, folder) for folder, n in counts.items() if n and folder not in targets)
    return rows, others
