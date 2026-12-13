"""相机侧操作：列槽位、备份、写入、校验、回滚。

所有写入都走同一套保险：
  读备份 → 落盘 → （非空槽需显式允许）→ 写入 → 读回逐字节比对

传输有两条：`usb`（默认，行为与以前完全一致）和 `wifi`（相机热点，PTP/IP）。
两条通道共用本文件的备份、覆盖守卫、读回校验与回滚逻辑。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from z30fit import payload as pl
from z30fit import ptpip
from z30fit.errors import CameraError
from z30fit.identity import load_or_create as load_identity
from z30fit.identity import read_existing as read_identity
from z30fit.paths import data_root

BACKUP_DIR = data_root() / "backups"
INDEX = BACKUP_DIR / "index.json"

# USB 下 C1..C9 = 0xC9..0xD1
SLOTS = {f"C{i}": 0x00C8 + i for i in range(1, 10)}
USB_SLOTS = SLOTS

# Wi-Fi（AP 模式）默认地址。Z30 的热点网关固定是 192.168.1.1。
WIFI_HOST = "192.168.1.1"
WIFI_PORT = 15740

TRANSPORTS = ("usb", "wifi")

# 相机是独占设备：网页一打开会并发发好几个请求，两个线程同时开同一个 USB 句柄
# 会直接拿到 Access denied。所有相机访问必须串行。Wi-Fi 同理（相机只服务一个会话）。
_CAM_LOCK = threading.RLock()

# USB 与 Wi-Fi 的异常都继承 CameraError；网络错误也归到这里。
_CAM_ERRORS = (CameraError,)


class CameraUnavailable(CameraError):
    pass


# -- Wi-Fi 持久会话 -------------------------------------------------------
# 相机在 PTP/IP 会话关闭后会退出「连接到计算机」，电脑随之切回普通网络。
# 网页端是多个 HTTP 请求：读槽位、写槽位各来一次。如果每个请求都开/关会话，
# 第一次读完相机就掉了，用户根本来不及写。所以 Wi-Fi 会话必须跨请求保持，
# 直到用户切换通道、手动断开，或空闲超时。
_SESSION = None
_SESSION_TRANSPORT: str | None = None
_SESSION_LAST = 0.0
_SESSION_IDLE = 1800.0  # 30 分钟没请求就自动断开，别让相机一直挂在连接模式
_SESSION_TIMER: threading.Timer | None = None


def _close_session_unlocked() -> None:
    global _SESSION, _SESSION_TRANSPORT, _SESSION_TIMER
    if _SESSION_TIMER is not None:
        _SESSION_TIMER.cancel()
        _SESSION_TIMER = None
    cam = _SESSION
    _SESSION = None
    _SESSION_TRANSPORT = None
    if cam is not None:
        try:
            cam.close()
        except Exception:  # noqa: BLE001
            pass


def close_session() -> None:
    """主动断开 Wi-Fi 持久会话（切换 USB 或用户点「断开」时）。"""
    with _CAM_LOCK:
        _close_session_unlocked()


def _session_timeout() -> None:
    with _CAM_LOCK:
        _close_session_unlocked()


def _touch_session() -> None:
    global _SESSION_LAST, _SESSION_TIMER
    _SESSION_LAST = time.monotonic()
    if _SESSION_TIMER is not None:
        _SESSION_TIMER.cancel()
    _SESSION_TIMER = threading.Timer(_SESSION_IDLE, _session_timeout)
    _SESSION_TIMER.daemon = True
    _SESSION_TIMER.start()


def _session_camera(transport: str, timeout: float = 8.0):
    """取 Wi-Fi 会话；没有就开一个并保持。调用方必须持有 _CAM_LOCK。"""
    global _SESSION, _SESSION_TRANSPORT
    if _SESSION is not None and _SESSION_TRANSPORT == transport:
        _touch_session()
        return _SESSION
    if _SESSION is not None:
        _close_session_unlocked()
    cam = _open(transport, timeout)
    _SESSION = cam
    _SESSION_TRANSPORT = transport
    _touch_session()
    return cam


@contextmanager
def _camera(transport: str, timeout: float = 8.0):
    """USB：一次请求一开一关（和以前完全一样）。

    Wi-Fi：跨请求保持同一个会话；只有出错时才丢弃，让下一次请求重连。
    """
    transport = normalize_transport(transport)
    if transport == "wifi":
        cam = _session_camera(transport, timeout)
        try:
            yield cam
        except _CAM_ERRORS:
            _close_session_unlocked()
            raise
    else:
        # 切回 USB 时，先把 Wi-Fi 会话关掉，别让相机一直等。
        if _SESSION is not None:
            _close_session_unlocked()
        cam = _open(transport, timeout)
        try:
            yield cam
        finally:
            try:
                cam.close()
            except Exception:  # noqa: BLE001
                pass


def connect_session(transport: str = "wifi", timeout: float = 8.0) -> dict:
    """显式建立持久会话（网页端「连接 Wi-Fi」用）。"""
    transport = normalize_transport(transport)
    with _CAM_LOCK:
        _session_camera(transport, timeout)
        return channel_info(transport)


def normalize_transport(value: str | None) -> str:
    """把界面/命令行传来的通道名归一化。未知值直接报错，不静默退回 USB。"""
    key = (value or "usb").strip().lower()
    if key in ("usb", ""):
        return "usb"
    if key in ("wifi", "wi-fi", "ap"):
        return "wifi"
    raise ValueError(f"未知连接方式 {value!r}，可用：usb / wifi")


def slot_id(name: str, mapping: dict[str, int] | None = None) -> int:
    key = str(name).strip().upper()
    table = mapping or SLOTS
    if key in table:
        return table[key]
    known = ", ".join(table) or "（一个都没发现）"
    raise ValueError(f"未知槽位 {name}，当前可用：{known}")


def _open(transport: str = "usb", timeout: float = 8.0):
    transport = normalize_transport(transport)
    try:
        if transport == "wifi":
            ident = load_identity()
            return ptpip.PtpIpCamera.open(
                host=WIFI_HOST,
                port=WIFI_PORT,
                host_id=bytes.fromhex(ident["host_id"]),
                host_name=ident["host_name"],
                timeout=timeout,
                retries=2,
                verbose=False,
            )
        # 延迟导入：只用 Wi-Fi 的机器不该因为缺 pyusb 就连 z30cam 都导入不了。
        try:
            import z30ptp
        except ImportError as exc:
            raise CameraUnavailable(f"USB 通道不可用：{exc}") from exc
        return z30ptp.PtpCamera.open(retries=2, verbose=False)
    except CameraUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CameraUnavailable(str(exc)) from exc


def _slot_map(cam, transport: str) -> dict[str, int]:
    """逻辑槽位 C1..C9 → 本次连接的实际槽位号。

    USB 与 Wi-Fi 都是同一套编号：C1..C9 = 0xC9..0xD1。
    Wi-Fi 下 0xC9–0xCF 返回 36 字节「仅参数」是正常的（C1–C7），
    0xD0/0xD1 可能是 614 字节（C8/C9）；不能按 614 筛选。
    """
    if transport != "wifi":
        return dict(SLOTS)
    found = cam.discover_slots()
    return {f"C{i + 1}": sid for i, sid in enumerate(found)}


def channel_info(transport: str = "usb") -> dict:
    """给 /api/env 用的只读状态（不连相机、不创建身份文件）。"""
    transport = normalize_transport(transport)
    info = {
        "transport": transport,
        "wifi_host": WIFI_HOST,
        "wifi_port": WIFI_PORT,
        "identity": None,
        "connected": bool(_SESSION is not None and _SESSION_TRANSPORT == transport),
    }
    if transport == "wifi":
        ident = read_identity()
        info["identity"] = (
            {"host_name": ident["host_name"], "host_id": ident["host_id"]}
            if ident else
            {"host_name": "", "host_id": "", "pending": True}
        )
    return info


def session_status(transport: str = "usb") -> dict:
    """网页端探活：Wi-Fi 会话还在不在。会发一个轻量 GetDeviceInfo。

    不能只看 `_SESSION is not None`：相机退出连接模式后，本地对象还在，
    但 socket 已经死了。探一次真相，失败就丢掉会话，界面才会变「未连接」。
    """
    transport = normalize_transport(transport)
    if transport != "wifi":
        return {"transport": transport, "connected": False}

    with _CAM_LOCK:
        cam = _SESSION
        if cam is None or _SESSION_TRANSPORT != "wifi":
            return {"transport": "wifi", "connected": False}
        try:
            cam.get_device_info()
            _touch_session()
            return {"transport": "wifi", "connected": True}
        except _CAM_ERRORS as exc:
            _close_session_unlocked()
            return {"transport": "wifi", "connected": False, "detail": str(exc)}


def describe_slot(data: bytes) -> dict:
    """把一段槽位数据翻译成可读状态。"""
    if not any(data):
        return {"state": "empty", "label": "空槽", "name": "", "size": len(data)}
    if len(data) == pl.PAYLOAD_SIZE:
        info = pl.parse_payload(data)
        return {
            "state": "full",
            "label": "完整配方（含曲线）",
            "name": info["name"],
            "size": len(data),
            "lut_monotone": info["lut_monotone"],
            "black": round(info["lut_first"] / 32767, 4),
            "white": round(info["lut_last"] / 32767, 4),
        }
    if len(data) == 36:
        return {
            "state": "params",
            "label": "仅参数（机身菜单建的，无曲线）",
            "name": data[2:0x16].rstrip(b"\x00").decode("ascii", "replace"),
            "size": len(data),
        }
    return {"state": "unknown", "label": f"未知形态（{len(data)}B）", "name": "", "size": len(data)}


def list_slots(probe_camera: bool = True, transport: str = "usb") -> list[dict]:
    """列 9 个自定义槽位。没插相机 / 没连热点时返回状态为 offline 的占位表。"""
    transport = normalize_transport(transport)
    out: list[dict] = []
    if not probe_camera:
        for name in SLOTS:
            out.append({"slot": name, **describe_slot(b"\x00" * 36)})
        return out

    try:
        timeout = 3.0 if transport == "wifi" else 8.0
        errors = 0
        last_error = ""
        with _CAM_LOCK, _camera(transport, timeout=timeout) as cam:
            mapping = _slot_map(cam, transport)
            for name in SLOTS:
                sid = mapping.get(name)
                if sid is None:
                    out.append({
                        "slot": name, "state": "missing",
                        "label": "这条网络配置文件下没有这个槽位",
                        "name": "", "size": 0,
                    })
                    continue
                try:
                    data = cam.get_pict_ctrl(sid)
                    out.append({"slot": name, **describe_slot(data)})
                except _CAM_ERRORS as exc:
                    errors += 1
                    last_error = str(exc)
                    out.append({"slot": name, "state": "error", "label": str(exc), "name": "", "size": 0})
            if transport == "wifi" and errors == len(SLOTS):
                # 9 个全错，基本是会话已经死了（相机退出/网络断了）。丢掉会话，
                # 下一次请求重新握手；不要让网页端抱着一个死连接。
                _close_session_unlocked()
                return [{"slot": n, "state": "offline", "label": "读取槽位失败",
                         "name": "", "size": 0, "detail": last_error} for n in SLOTS]
    except CameraUnavailable as exc:
        return [{"slot": n, "state": "offline", "label": "相机未连接", "name": "", "size": 0, "detail": str(exc)} for n in SLOTS]
    except _CAM_ERRORS as exc:
        return [{"slot": n, "state": "offline", "label": "读取槽位失败", "name": "", "size": 0, "detail": str(exc)} for n in SLOTS]
    return out


def save_backup(slot: str, data: bytes) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = BACKUP_DIR / f"{stamp}_{slot}_{len(data)}B.bin"
    path.write_bytes(data)

    idx: list[dict] = []
    if INDEX.exists():
        try:
            idx = json.loads(INDEX.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            idx = []
    idx.append({"file": path.name, "slot": slot, "size": len(data), "time": stamp,
                "empty": not any(data)})
    INDEX.write_text(json.dumps(idx[-200:], ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def latest_backup(slot: str) -> Path | None:
    if not INDEX.exists():
        return None
    try:
        idx = json.loads(INDEX.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    for item in reversed(idx):
        if item["slot"] == slot:
            p = BACKUP_DIR / item["file"]
            if p.exists():
                return p
    return None


def write_slot(
    payload: bytes,
    slot: str = "C9",
    allow_overwrite: bool = False,
    name_hint: str = "",
    transport: str = "usb",
) -> dict:
    """写入并校验。返回结构化结果，不抛异常（除相机不可用）。"""
    transport = normalize_transport(transport)
    if len(payload) != pl.PAYLOAD_SIZE:
        return {"ok": False, "stage": "payload", "message": f"载荷必须 614 字节，当前 {len(payload)}"}

    with _CAM_LOCK, _camera(transport) as cam:
        try:
            mapping = _slot_map(cam, transport)
        except _CAM_ERRORS as exc:
            return {"ok": False, "stage": "slot", "message": f"读取槽位表失败：{exc}"}
        try:
            sid = slot_id(slot, mapping)
        except ValueError as exc:
            return {"ok": False, "stage": "slot", "message": str(exc)}

        try:
            original = cam.get_pict_ctrl(sid)
        except _CAM_ERRORS as exc:
            return {"ok": False, "stage": "backup", "message": f"读取原槽位失败：{exc}"}

        backup = save_backup(slot, original)
        was_empty = not any(original)
        if not was_empty and not allow_overwrite:
            return {
                "ok": False,
                "stage": "guard",
                "message": f"{slot} 里已有内容，需要确认覆盖",
                "occupied": True,
                "backup": backup.name,
                "current": describe_slot(original),
            }

        try:
            cam.set_pict_ctrl(sid, payload)
        except _CAM_ERRORS as exc:
            return {"ok": False, "stage": "write", "message": f"写入被拒：{exc}", "backup": backup.name}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "stage": "write",
                "message": f"写入异常：{type(exc).__name__}：{exc}",
                "backup": backup.name,
                "hint": "若相机无响应，关机拔电池 10 秒后开机，再从备份回滚",
            }

        time.sleep(0.3)
        try:
            back = cam.get_pict_ctrl(sid)
        except _CAM_ERRORS as exc:
            return {"ok": False, "stage": "verify", "message": f"读回失败：{exc}", "backup": backup.name}

    if back == payload:
        return {
            "ok": True,
            "stage": "done",
            "slot": slot,
            "message": f"已写入 {slot} 并逐字节校验通过",
            "backup": backup.name,
            "was_empty": was_empty,
        }

    diffs = pl.diff_payloads(payload, back)
    return {
        "ok": False,
        "stage": "verify",
        "message": f"读回不一致（{len(diffs)} 处差异，读回 {len(back)} 字节）",
        "backup": backup.name,
        "diffs": [{"offset": f"0x{o:03X}", "wrote": a, "read": b} for o, a, b in diffs[:10]],
    }


def rollback(slot: str = "C9", backup: str | None = None, transport: str = "usb") -> dict:
    """把槽位恢复到某次写入前的状态。"""
    transport = normalize_transport(transport)
    path = (BACKUP_DIR / backup) if backup else latest_backup(slot)
    if path is None or not path.exists():
        return {"ok": False, "message": f"找不到 {slot} 的备份"}

    data = path.read_bytes()
    with _CAM_LOCK, _camera(transport) as cam:
        try:
            mapping = _slot_map(cam, transport)
        except _CAM_ERRORS as exc:
            return {"ok": False, "message": f"读取槽位表失败：{exc}"}
        try:
            sid = slot_id(slot, mapping)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

        try:
            if len(data) == pl.PAYLOAD_SIZE:
                cam.set_pict_ctrl(sid, data)
                time.sleep(0.3)
                back = cam.get_pict_ctrl(sid)
                ok = back == data
            else:
                # 备份是 36 字节的「仅参数」形态或全零空槽：无法用 0x90CD 写回。
                # Wi-Fi 通道不执行 0x90CE（破坏性），只能让用户换 USB。
                if transport == "wifi":
                    return {
                        "ok": False,
                        "message": "这份备份是「仅参数/空槽」形态，Wi-Fi 通道不执行删槽（0x90CE）。"
                                   "请改用 USB 连接回滚。",
                    }
                cam.delete_pict_ctrl(sid)
                back = cam.get_pict_ctrl(sid)
                ok = not any(back)
        except _CAM_ERRORS as exc:
            return {"ok": False, "message": f"回滚失败：{exc}"}

    return {
        "ok": ok,
        "message": f"{slot} 已从 {path.name} 恢复" if ok else f"回滚后读回不一致（{len(back)} 字节）",
        "file": path.name,
    }


def delete_slot(slot: str = "C9", transport: str = "usb") -> dict:
    """删除自定义槽位（破坏性，仅在明确清理时调用）。"""
    transport = normalize_transport(transport)
    if transport == "wifi":
        return {
            "ok": False,
            "message": "Wi-Fi 通道不执行删槽（0x90CE 是破坏性的）。请改用 USB 连接。",
        }

    with _CAM_LOCK, _camera(transport) as cam:
        try:
            sid = slot_id(slot)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        try:
            cam.delete_pict_ctrl(sid)
        except _CAM_ERRORS as exc:
            return {"ok": False, "message": f"删除失败：{exc}"}
        try:
            back = cam.get_pict_ctrl(sid)
        except _CAM_ERRORS:
            back = b""
    return {"ok": not any(back), "message": f"{slot} 已删除" if not any(back) else f"{slot} 仍有 {len(back)} 字节"}
