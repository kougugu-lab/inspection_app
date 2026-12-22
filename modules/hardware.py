# hardware.py - GPIO ラッパー・モック・カメラ共通処理

import os
import sys
import threading

import cv2


class MockManager:
    """全モックデバイスの状態を管理するクラス"""
    inputs = {}   # pin -> MockInput
    outputs = {}  # pin -> MockDevice (Output)

    @classmethod
    def register_input(cls, device):
        cls.inputs[str(device.pin)] = device

    @classmethod
    def register_output(cls, device):
        cls.outputs[str(device.pin)] = device

    @classmethod
    def set_input(cls, pin, value):
        """外部から仮想入力を入れる"""
        p = str(pin)
        if p in cls.inputs:
            dev = cls.inputs[p]
            old_val = dev._value
            dev._value = bool(value)
            if not old_val and dev._value and dev.when_activated:
                dev.when_activated()
            elif old_val and not dev._value and dev.when_deactivated:
                dev.when_deactivated()

    @classmethod
    def get_input_state(cls, pin):
        """仮想入力の状態を取得する"""
        p = str(pin)
        if p in cls.inputs:
            return cls.inputs[p]._value
        return False

    @classmethod
    def get_output_state(cls, pin):
        """仮想出力の状態を取得する"""
        p = str(pin)
        if p in cls.outputs:
            return cls.outputs[p].is_active
        return False


class MockDevice:
    """出力デバイスのモック"""
    def __init__(self, pin, *args, **kwargs):
        self.pin = pin
        self._active = False
        MockManager.register_output(self)

    def on(self):
        self._active = True

    def off(self):
        self._active = False

    @property
    def is_active(self):
        return self._active

    def close(self):
        pass


class MockInput(MockDevice):
    """入力デバイスのモック"""
    def __init__(self, pin, *args, **kwargs):
        self.pin = pin
        self._value = False
        self.when_activated = None
        self.when_deactivated = None
        MockManager.register_input(self)

    @property
    def is_active(self):
        return self._value

    def on(self):
        # 入力デバイスに対して on/off は通常使わないが、
        # 基底クラスの互換性のために実装
        self._value = True
        if self.when_activated: self.when_activated()

    def off(self):
        self._value = False
        if self.when_deactivated: self.when_deactivated()


# Windows / macOS / 非Linux 環境では Raspberry Pi の実機 GPIO は存在しないため、
# 不要な PinFactory 探索や警告ログを完全にスキップして即座にモックを使用する (GPIO_AVAILABLE = False)
if not sys.platform.startswith("linux"):
    GPIO_AVAILABLE = False
    DigitalInputDevice = MockInput
    OutputDevice = MockDevice
else:
    try:
        from gpiozero import DigitalInputDevice as _DigitalInputDevice
        from gpiozero import OutputDevice as _OutputDevice
        # gpiozero のインポートが成功 = ラズパイ(GPIO対応)環境
        GPIO_AVAILABLE = True

        def DigitalInputDevice(pin, *args, **kwargs):
            """DigitalInputDevice ラッパー。
            ピン番号が無効 (<=0) の場合は事前にモックへフォールバック。
            gpiozero 自体は利用可能なので GPIO_AVAILABLE は変更しない。
            """
            try:
                p = int(pin)
            except (TypeError, ValueError):
                p = -1
            if p <= 0:
                # 未設定ピン(-1等) → モックを返す（GPIO_AVAILABLE は変えない）
                return MockInput(p, *args, **kwargs)
            try:
                return _DigitalInputDevice(p, *args, **kwargs)
            except Exception as e:
                print(f"ピン {p} でDigitalInputDevice初期化失敗、モックを使用: {e}")
                return MockInput(p, *args, **kwargs)

        def OutputDevice(pin, *args, **kwargs):
            """OutputDevice ラッパー。
            ピン番号が無効 (<=0) の場合は事前にモックへフォールバック。
            gpiozero 自体は利用可能なので GPIO_AVAILABLE は変更しない。
            """
            try:
                p = int(pin)
            except (TypeError, ValueError):
                p = -1
            if p <= 0:
                # 未設定ピン(-1等) → モックを返す（GPIO_AVAILABLE は変えない）
                return MockDevice(p, *args, **kwargs)
            try:
                return _OutputDevice(p, *args, **kwargs)
            except Exception as e:
                print(f"ピン {p} でOutputDevice初期化失敗、モックを使用: {e}")
                return MockDevice(p, *args, **kwargs)

    except ImportError:
        GPIO_AVAILABLE = False
        DigitalInputDevice = MockInput
        OutputDevice = MockDevice

def is_gpio_available():
    """現在のGPIOの有効状態を返す"""
    return GPIO_AVAILABLE


# ---------------------------------------------------------------------------
# カメラ
# ---------------------------------------------------------------------------
def resolve_camera_index(cam_cfg):
    """Linux環境で物理USBポート(by_path)が現在どの /dev/videoX に割り当てられているか動的に解決する"""
    if sys.platform.startswith("linux"):
        b_path = cam_cfg.get("by_path")
        if b_path and os.path.exists(b_path):
            try:
                bname = os.path.basename(os.path.realpath(b_path))
                if bname.startswith("video") and bname[5:].isdigit():
                    return int(bname[5:])
            except Exception:
                pass
    try:
        return int(cam_cfg.get("index", 0))
    except (ValueError, TypeError):
        return 0


class QRCamera:
    """QR読取専用カメラ。検査カメラ(caps)とは独立して管理する"""

    def __init__(self, cam_cfg, capture_res="1280x720"):
        self.index = resolve_camera_index(cam_cfg)
        self.capture_res = capture_res
        self._cap = None
        self._lock = threading.Lock()

    def open(self):
        """カメラを開く。成功すれば True"""
        backend = cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY
        cap = cv2.VideoCapture(self.index, backend)
        if not cap.isOpened():
            cap.release()
            return False
        w, h = map(int, self.capture_res.split("x"))
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        with self._lock:
            self._cap = cap
        return True

    def read(self, discard_stale=False):
        """1枚取得する。discard_stale=True なら、溜まっている古い画像を捨ててから取得する"""
        with self._lock:
            if self._cap is None:
                return None
            if discard_stale:
                for _ in range(4):
                    self._cap.grab()
            ok, frame = self._cap.read()
            return frame if ok else None

    def close(self):
        with self._lock:
            if self._cap is not None:
                self._cap.release()
                self._cap = None
