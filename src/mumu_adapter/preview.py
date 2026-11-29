"""从 MuMu 主显示屏读取一帧，返回独立的 RGB 图像。"""

import ctypes as C
from pathlib import Path

from PIL import Image


def renderer_sdk(manager: Path) -> tuple[Path, Path | None]:
    root = (
        manager.parent.parent
        if manager.parent.name.lower() in {"nx_main", "shell"}
        else manager.parent
    )
    dll = next(
        (
            path
            for folder in ("nx_main", "shell")
            if (path := root / folder / "sdk" / "external_renderer_ipc.dll").is_file()
        ),
        None,
    )
    return root, dll


def capture_frame(manager: Path, index: int) -> Image.Image:
    from _ctypes import FreeLibrary

    root, dll = renderer_sdk(manager)
    if dll is None:
        raise FileNotFoundError("MuMu renderer SDK unavailable")
    sdk = C.CDLL(str(dll))
    try:
        sdk.nemu_connect.argtypes = [C.c_wchar_p, C.c_int]
        sdk.nemu_disconnect.argtypes = [C.c_int]
        sdk.nemu_disconnect.restype = None
        sdk.nemu_capture_display.argtypes = [
            C.c_int,
            C.c_uint,
            C.c_int,
            C.POINTER(C.c_int),
            C.POINTER(C.c_int),
            C.c_void_p,
        ]
        handle = sdk.nemu_connect(str(root), index)
        if handle <= 0:
            raise RuntimeError("MuMu renderer unavailable")
        try:
            width, height = C.c_int(), C.c_int()
            capture = sdk.nemu_capture_display
            # 部分 SDK 在只查询尺寸时返回缓冲区不足，尺寸本身仍有效。
            capture(handle, 0, 0, C.byref(width), C.byref(height), None)
            size = width.value, height.value
            length = size[0] * size[1] * 4
            if min(size) <= 0 or length > 128 * 1024**2:
                raise RuntimeError("Invalid MuMu frame dimensions")
            pixels = C.create_string_buffer(length)
            if capture(
                handle, 0, length, C.byref(width), C.byref(height), pixels
            ) or size != (width.value, height.value):
                raise RuntimeError("MuMu frame unavailable")
            return Image.frombytes(
                "RGBA", size, pixels.raw, "raw", "RGBA", 0, -1
            ).convert("RGB")
        finally:
            sdk.nemu_disconnect(handle)
    finally:
        FreeLibrary(sdk._handle)
