"""相机通道的公共错误基类。

USB（pyusb）和 Wi‑Fi（PTP/IP）是两条独立通道：只用 Wi‑Fi 的机器不应该被迫装 pyusb。
所以错误基类放在这个不依赖任何第三方库的小模块里，两边各自继承。
"""

from __future__ import annotations


class CameraError(RuntimeError):
    """相机通道错误的基类。带 `code` 的表示相机回了 PTP 响应码。"""

    def __init__(self, message: str = "", code: int | None = None):
        self.code = code
        super().__init__(message)
