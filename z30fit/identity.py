"""PTP/IP 主机身份：首次生成一次，之后一直用它。

相机的一条网络配置文件只记住「第一个连上它的主机」。所以身份不能每次连接都换，
否则在已认领的配置上会被 Init_Fail。身份存在数据目录里：

    <数据目录>/ptp_identity.json

它会跟着默认 / 便携 / 源码三种数据目录走（见 `z30fit/paths.py`），
升级、换 exe 目录都不会丢。重装系统或删掉这个文件等于换了一台设备，
需要在相机上新建一条网络配置文件。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import paths
from .ptpip import random_identity

FILENAME = "ptp_identity.json"
_HOST_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_NAME_RE = re.compile(r"^[\x20-\x7E]{1,30}$")


def _valid(host_id: str, host_name: str) -> bool:
    return bool(_HOST_ID_RE.match(host_id or "")) and bool(_NAME_RE.match(host_name or ""))


def read_existing(path: Path | None = None) -> dict | None:
    """只读。没有文件或内容不合法时返回 None，不创建任何东西。"""
    p = Path(path) if path is not None else paths.writable(FILENAME)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    host_id = str(data.get("host_id", ""))
    host_name = str(data.get("host_name", ""))
    if not _valid(host_id, host_name):
        return None
    return {
        "host_id": host_id.lower(),
        "host_name": host_name,
        "created": data.get("created", ""),
        "note": data.get("note", ""),
    }


def load_or_create(path: Path | None = None) -> dict:
    """读身份；没有或坏了就生成一份并落盘。"""
    existing = read_existing(path)
    if existing is not None:
        return existing

    p = Path(path) if path is not None else paths.writable(FILENAME)
    host_id, host_name = random_identity()
    data = {
        "host_id": host_id.hex(),
        "host_name": host_name,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "相机 Wi-Fi 的主机身份。删掉它等于换设备，需要在相机上新建网络配置文件。",
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return data
