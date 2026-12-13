"""PTP/IP over TCP —— 相机 Wi-Fi（AP 模式）传输层。

协议事实来自 2026-11-22 的 Z30 真机抓包与实测（固件 V1.20），
参考实现是 `tools/probe_wifi.py`（已真机验证）。这里把它收敛成与
`z30ptp.PtpCamera` 同形的类，供 `z30cam` 在 USB / Wi-Fi 之间切换。

关键约定（改之前先读 `.workbuddy/memory/2026-11-22.md`）：

  · 帧 = 4 字节小端总长（含自身）+ 包体
  · Init 请求 = 类型4(=1) + 连接号4 + 主机ID12 + UTF-16名 + NUL + 版本4
    （抓包里 56 字节是因为 WTU 的主机名恰好 15 个字符；本项目也生成 15 字符名，
    所以正常情况下也是 56 字节。长度按结构算，不要写死。）
  · Init 应答 = 类型4(=2) + 连接号4 + 相机ID16 + 名字 + 版本
  · 操作请求 = 类型4(=6) + DataPhaseInfo4 + 操作码2 + 事务号4 + 参数4*n
  · 写 0x90CD **必须** StartData + EndData(载荷)；用 Data 带载荷会回 0x201F
  · 0x9010 不需要，发了反而让下一次读取超时
  · 槽位与 USB 同一套编号：C1..C9 = 0xC9..0xD1。
    0xC9–0xCF 返回 36 字节是 C1–C7 的「仅参数」形态（名字如 STANDARD-02），
    不是内置描述符；0xD0/0xD1 可能是 614 字节（C8/C9）。不能按 614 筛选。

**不实现 0x90CE 删槽**：它是破坏性的，Wi-Fi 侧不提供这个动作。
"""

from __future__ import annotations

import secrets
import socket
import struct
import time

from .errors import CameraError

DEFAULT_HOST = "192.168.1.1"
DEFAULT_PORT = 15740

# Wi-Fi 下自定义槽位与 USB 是同一套编号：0xC9 = C1 … 0xD1 = C9。
# 0xC9–0xCF 返回 36 字节，那是 C1–C7 的「仅参数」形态（名字如 STANDARD-02），
# 不是内置影调描述符；0xD0/0xD1 可能是 614 字节（含曲线）。**不能按 614 筛选**。
# 早前记忆里「0xC9–0xCF 是内置描述符、自定义从 0xD0 起」是误判，已由真机扫描纠正。
CUSTOM_SLOT_FIRST = 0xC9
CUSTOM_SLOT_COUNT = 9

# 包类型（PTP/IP）
TYPE_INIT_COMMAND_REQUEST = 1
TYPE_INIT_COMMAND_ACK = 2
TYPE_INIT_EVENT_REQUEST = 3
TYPE_INIT_EVENT_ACK = 4
TYPE_INIT_FAIL = 5
TYPE_OPERATION_REQUEST = 6
TYPE_OPERATION_RESPONSE = 7
TYPE_EVENT = 8
TYPE_START_DATA = 9
TYPE_DATA = 10
TYPE_END_DATA = 12

OP_GET_DEVICE_INFO = 0x1001
OP_OPEN_SESSION = 0x1002
OP_CLOSE_SESSION = 0x1003
OP_GET_PICT_CTRL = 0x90CC
OP_SET_PICT_CTRL = 0x90CD

RC_OK = 0x2001
RC_SESSION_ALREADY_OPEN = 0x201E

RC_NAMES = {
    0x2001: "OK",
    0x2002: "GeneralError",
    0x2003: "SessionNotOpen",
    0x2004: "InvalidTransactionID",
    0x2005: "OperationNotSupported",
    0x2006: "ParameterNotSupported",
    0x2007: "IncompleteTransfer",
    0x2009: "InvalidObjectHandle",
    0x200F: "AccessDenied",
    0x2019: "DeviceBusy",
    0x201D: "InvalidParameter",
    0x201E: "SessionAlreadyOpen",
    0x201F: "TransactionCancelled",
}


class PtpIpError(CameraError):
    """Wi-Fi 通道的错误。`code` 只在相机回了 PTP 响应码时才有。"""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(
            message if code is None
            else f"{message}（相机返回 0x{code:04X}：{rc_text(code)}）",
            code,
        )


class PtpIpUnsupported(PtpIpError):
    """这条通道不支持该动作（例如 Wi-Fi 下不删槽）。"""


class PtpIpHandshakeError(PtpIpError):
    """Init_Fail：相机明确拒绝了这台主机。重试不会变，别浪费时间。"""


def rc_text(code: int) -> str:
    return RC_NAMES.get(code, "未知错误码")


def build_init_body(host_id: bytes, host_name: str, connection_number: int) -> bytes:
    """拼 Init Command Request 包体。

    主机 ID 是 12 字节，不是标准 PTP/IP 的 16 字节 GUID——长度按实测写。
    包体长度 = 8 + 12 + len(名字的 UTF-16LE) + 2 + 4，随主机名变化。
    """
    if len(host_id) != 12:
        raise ValueError(f"主机 ID 必须是 12 字节，实际 {len(host_id)}")
    if not host_name:
        raise ValueError("主机名不能为空")
    try:
        name = host_name.encode("utf-16-le")
    except UnicodeEncodeError as exc:  # pragma: no cover - 正常身份是 ASCII
        raise ValueError(f"主机名无法编码为 UTF-16：{exc}") from exc
    return (
        struct.pack("<II", TYPE_INIT_COMMAND_REQUEST, int(connection_number) & 0xFFFFFFFF)
        + host_id
        + name
        + b"\x00\x00"
        + struct.pack("<I", 0x00010000)
    )


def build_init_event_request(connection_number: int) -> bytes:
    return struct.pack("<II", TYPE_INIT_EVENT_REQUEST, int(connection_number) & 0xFFFFFFFF)


def build_operation_request(opcode: int, transaction: int, params=(), data_phase: int = 1) -> bytes:
    body = struct.pack("<IIHI", TYPE_OPERATION_REQUEST, data_phase, opcode, transaction)
    for value in params:
        body += struct.pack("<I", int(value) & 0xFFFFFFFF)
    return body


def build_start_data(transaction: int, total: int) -> bytes:
    return struct.pack("<IIQ", TYPE_START_DATA, transaction, int(total))


def build_end_data(transaction: int, payload: bytes) -> bytes:
    return struct.pack("<II", TYPE_END_DATA, transaction) + payload


def random_identity() -> tuple[bytes, str]:
    """生成 12 字节主机 ID + 15 字符 ASCII 主机名。只在首次安装时用一次。

    名字取 15 字符是为了让 Init 请求正好 56 字节，与抓包里的 WTU 包长一致；
    协议本身允许变长（名字 UTF-16 + NUL），但少一个变量少一份风险。
    """
    host_id = secrets.token_bytes(12)
    suffix = host_id[-4:].hex().upper()[:7]
    return host_id, f"Z30TONE-{suffix}"


def ptp_string(data: bytes, pos: int) -> tuple[str, int]:
    """PTP 字符串：[1 字节字符数][UTF-16LE]。"""
    if pos >= len(data):
        return "", pos
    n = data[pos]
    if n == 0:
        return "", pos + 1
    raw = data[pos + 1: pos + 1 + n * 2]
    return raw.decode("utf-16-le", "replace").rstrip("\x00"), pos + 1 + n * 2


def parse_device_info(data: bytes) -> dict:
    """解 DeviceInfo。未认领配置下只有 351 字节 / 5 个操作码，属正常现象。

    **不要用这里的 ops 去判断能不能写**——未认领时 0x90CC/0x90CD 可能不在表里，
    但读写照样可用（真机实测）。
    """
    pos = 0
    std_ver = struct.unpack_from("<H", data, pos)[0]; pos += 2
    vendor_id = struct.unpack_from("<I", data, pos)[0]; pos += 4
    vendor_ver = struct.unpack_from("<H", data, pos)[0]; pos += 2
    vendor_desc, pos = ptp_string(data, pos)
    pos += 2  # FunctionalMode

    def code_array(p: int) -> tuple[list[int], int]:
        n = struct.unpack_from("<I", data, p)[0]
        p += 4
        vals = list(struct.unpack_from(f"<{n}H", data, p))
        return vals, p + n * 2

    ops, pos = code_array(pos)
    _events, pos = code_array(pos)
    _props, pos = code_array(pos)
    _fmts, pos = code_array(pos)
    _ifmts, pos = code_array(pos)
    manufacturer, pos = ptp_string(data, pos)
    model, pos = ptp_string(data, pos)
    firmware, pos = ptp_string(data, pos)
    serial, pos = ptp_string(data, pos)
    return {
        "std_ver": std_ver,
        "vendor_id": vendor_id,
        "vendor_ver": vendor_ver,
        "vendor_desc": vendor_desc,
        "ops": ops,
        "manufacturer": manufacturer,
        "model": model,
        "firmware": firmware,
        "serial": serial,
    }


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = b""
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise PtpIpError("相机断开了连接")
        buf += chunk
    return buf


class PtpIpCamera:
    """一台通过 Wi-Fi 连接的 Z30。用法与 `z30ptp.PtpCamera` 一致：

        with PtpIpCamera.open() as cam:
            data = cam.get_pict_ctrl(slot)
    """

    supports_delete = False

    def __init__(
        self,
        host: str,
        port: int,
        host_id: bytes,
        host_name: str,
        timeout: float = 8.0,
        verbose: bool = False,
    ):
        self.host = host
        self.port = port
        self.host_id = host_id
        self.host_name = host_name
        self.timeout = timeout
        self.verbose = verbose

        self.sock: socket.socket | None = None
        self.event_sock: socket.socket | None = None
        self.connection_number = 1
        self.txn = 1

        self.camera_name = ""
        self.camera_id = ""
        self.slot_ids: list[int] = []

    # -- 打开与握手 -------------------------------------------------------

    @classmethod
    def open(
        cls,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        host_id: bytes | None = None,
        host_name: str | None = None,
        timeout: float = 8.0,
        retries: int = 2,
        verbose: bool = False,
        open_events: bool = True,
    ) -> "PtpIpCamera":
        if host_id is None or host_name is None:
            from .identity import load_or_create

            ident = load_or_create()
            host_id = bytes.fromhex(ident["host_id"])
            host_name = ident["host_name"]

        last: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            cam = cls(host, port, host_id, host_name, timeout, verbose)
            try:
                cam.connect()
                cam.handshake()
                if open_events:
                    cam.open_event_channel()
                cam.open_session()
                return cam
            except PtpIpHandshakeError:
                # Init_Fail 是确定性的：同一条配置不会因为再试一次就放行。
                cam.close()
                raise
            except Exception as exc:  # noqa: BLE001 - 要重试
                last = exc
                cam.close()
                if verbose:
                    print(f"  第 {attempt}/{retries} 次 Wi-Fi 握手失败：{type(exc).__name__}: {exc}")
                if attempt < retries:
                    time.sleep(0.6)

        raise PtpIpError(
            f"连接相机 Wi-Fi 失败（{host}:{port}）：{last}\n"
            "检查：\n"
            "  · 电脑/手机是否已连上相机热点\n"
            "  · 相机是否停在「连接到计算机」\n"
            "  · 这条网络配置文件是否已经被别的设备认领（被认领后只认那台设备）"
        ) from last

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.sock = sock
        self._log(f"TCP 已连接 {self.host}:{self.port}")

    def handshake(self) -> dict:
        conn = secrets.randbits(32) or 1
        self._send_packet(build_init_body(self.host_id, self.host_name, conn))
        self._log("  → Init Command Request")
        ptype, ack = self._recv_packet()
        if ptype == TYPE_INIT_FAIL:
            reason = struct.unpack_from("<I", ack, 4)[0] if len(ack) >= 8 else -1
            raise PtpIpHandshakeError(
                f"相机拒绝握手（Init_Fail，原因 {reason}）：这条网络配置文件已经被另一台主机认领。\n"
                "这不是网络不通。请在相机上删除这条配置文件，重新走：\n"
                "  设置 → 网络 → 连接到计算机 → 新建配置文件 → 直接连接到计算机\n"
                "不要先用 WTU 配对，也不要在后台留着 WTU / NkPtpipStorage。\n"
                "新建的那条在第一次连接前是未认领的，谁先连上就归谁。"
            )
        if ptype != TYPE_INIT_COMMAND_ACK:
            raise PtpIpError(f"期望 Init_Ack(2)，收到包类型 {ptype}")
        if len(ack) < 24:
            raise PtpIpError(f"Init_Ack 太短：{len(ack)} 字节")

        self.connection_number = struct.unpack_from("<I", ack, 4)[0]
        self.camera_id = ack[8:24].hex()
        self.camera_name = self._utf16_from(ack, 24)
        self._log(
            f"  ← Init_Ack：连接号 {self.connection_number}，"
            f"相机「{self.camera_name}」，相机 ID {self.camera_id}"
        )
        return {
            "conn": self.connection_number,
            "name": self.camera_name,
            "cam_id": self.camera_id,
        }

    def open_event_channel(self) -> None:
        """另开一条 TCP 发 Init_Event_Request。失败不影响主通道。"""
        try:
            s = socket.create_connection((self.host, self.port), timeout=min(self.timeout, 3.0))
            s.settimeout(min(self.timeout, 3.0))
            s.sendall(self._framed(build_init_event_request(self.connection_number)))
            total = struct.unpack("<I", _recv_exact(s, 4))[0]
            body = _recv_exact(s, total - 4)
            ptype = struct.unpack_from("<I", body, 0)[0]
            if ptype == TYPE_INIT_EVENT_ACK:
                self.event_sock = s
                self._log("  ← 事件通道已建立")
            else:
                s.close()
                self._log(f"  ← 事件通道被拒（类型 {ptype}），继续用主通道")
        except Exception as exc:  # noqa: BLE001
            self._log(f"  ← 事件通道失败（{type(exc).__name__}: {exc}），继续用主通道")

    def open_session(self) -> None:
        code, _ = self.transact(OP_OPEN_SESSION, (1,))
        if code == RC_SESSION_ALREADY_OPEN:
            self._log("  会话已开，先关再开")
            self.transact(OP_CLOSE_SESSION)
            code, _ = self.transact(OP_OPEN_SESSION, (1,))
        if code != RC_OK:
            raise PtpIpError("OpenSession 失败", code)
        self._log("  会话已建立")

    # -- 业务 -------------------------------------------------------------

    def get_device_info(self) -> dict:
        code, data = self.transact(OP_GET_DEVICE_INFO, expect_data=True)
        if code != RC_OK:
            raise PtpIpError("GetDeviceInfo 失败", code)
        return parse_device_info(data)

    def get_pict_ctrl(self, slot: int) -> bytes:
        """0x90CC：读槽位。36 字节是「仅参数」形态，614 字节是含曲线的完整配方。"""
        code, data = self.transact(OP_GET_PICT_CTRL, (slot, 0), expect_data=True)
        if code != RC_OK:
            raise PtpIpError(f"读槽位 0x{slot:02X} 失败", code)
        return data

    def set_pict_ctrl(self, slot: int, payload: bytes, second_param: int = 0) -> int:
        """0x90CD：写槽位。数据必须放在 EndData 里（实测唯一被接受的写法）。"""
        if len(payload) != 614:
            raise ValueError(f"载荷必须是 614 字节，实际 {len(payload)}")
        code, _ = self.transact(
            OP_SET_PICT_CTRL,
            (slot, second_param),
            data_out=payload,
        )
        if code != RC_OK:
            raise PtpIpError(f"写槽位 0x{slot:02X} 失败", code)
        return RC_OK

    def delete_pict_ctrl(self, slot: int) -> None:
        raise PtpIpUnsupported(
            "Wi-Fi 通道不执行 0x90CE 删槽（破坏性）。"
            "需要删槽请改用 USB 连接，或在相机菜单里操作。"
        )

    def discover_slots(self, start: int = CUSTOM_SLOT_FIRST, count: int = CUSTOM_SLOT_COUNT) -> list[int]:
        """返回 Wi‑Fi 下 C1..C9 对应的实际槽位号：0xC9..0xD1（与 USB 相同）。

        以前这里只收集 614 字节的槽位，结果只看到 C8/C9，C1–C7 的 36 字节
        「仅参数」槽被漏掉。槽位按 C 编号固定，内容形态（614 / 36 / 空）
        只影响显示，不影响编号。
        """
        ids = list(range(start, start + count))
        self.slot_ids = ids
        self._log(f"  ← 自定义槽位 C1–C9 → {['0x%02X' % s for s in ids]}")
        return ids

    # -- 事务 -------------------------------------------------------------

    def transact(
        self,
        opcode: int,
        params=(),
        data_out: bytes | None = None,
        expect_data: bool = False,
    ) -> tuple[int, bytes]:
        txn = self.txn
        self.txn += 1
        phase = 2 if data_out is not None else (3 if expect_data else 1)

        self._send_packet(build_operation_request(opcode, txn, params, phase))
        if data_out is not None:
            self._send_packet(build_start_data(txn, len(data_out)))
            # 关键：载荷放在 EndData，不要用 Data 包（会被回 0x201F）
            self._send_packet(build_end_data(txn, data_out))

        chunks: list[bytes] = []
        while True:
            ptype, pkt = self._recv_packet()
            if ptype == TYPE_OPERATION_RESPONSE:
                code = struct.unpack_from("<H", pkt, 4)[0]
                rtxn = struct.unpack_from("<I", pkt, 6)[0]
                if rtxn != txn:
                    continue
                return code, b"".join(chunks)
            if ptype in (TYPE_START_DATA, TYPE_DATA, TYPE_END_DATA):
                rtxn = struct.unpack_from("<I", pkt, 4)[0]
                if rtxn != txn:
                    continue
                if ptype in (TYPE_DATA, TYPE_END_DATA) and len(pkt) > 8:
                    chunks.append(pkt[8:])
            elif ptype == TYPE_EVENT:
                continue
            else:
                self._log(f"    ← 忽略包类型 {ptype}")

    # -- 收发 -------------------------------------------------------------

    @staticmethod
    def _framed(body: bytes) -> bytes:
        return struct.pack("<I", len(body) + 4) + body

    def _send_packet(self, body: bytes) -> None:
        if self.sock is None:
            raise PtpIpError("尚未连接相机")
        self.sock.sendall(self._framed(body))

    def _recv_packet(self) -> tuple[int, bytes]:
        if self.sock is None:
            raise PtpIpError("尚未连接相机")
        try:
            total = struct.unpack("<I", _recv_exact(self.sock, 4))[0]
            if total < 4 or total > 8 * 1024 * 1024:
                raise PtpIpError(f"包长度异常：{total}")
            body = _recv_exact(self.sock, total - 4)
        except socket.timeout as exc:
            raise PtpIpError(
                "相机没有响应（超时）。确认相机没熄屏、且仍停在「连接到计算机」"
            ) from exc
        except OSError as exc:
            raise PtpIpError(f"网络错误：{exc}") from exc
        ptype = struct.unpack_from("<I", body, 0)[0] if len(body) >= 4 else -1
        return ptype, body

    def close(self) -> None:
        try:
            if self.sock is not None:
                old = self.sock.gettimeout()
                try:
                    self.sock.settimeout(0.8)
                    txn = self.txn
                    self.txn += 1
                    self._send_packet(build_operation_request(OP_CLOSE_SESSION, txn))
                    self._recv_packet()
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        self.sock.settimeout(old)
                    except OSError:
                        pass
        finally:
            try:
                if self.event_sock is not None:
                    self.event_sock.close()
            except OSError:
                pass
            try:
                if self.sock is not None:
                    self.sock.close()
            except OSError:
                pass
            self.event_sock = None
            self.sock = None

    # -- 小工具 -----------------------------------------------------------

    def _log(self, message: str) -> None:
        if self.verbose:
            print(message)

    @staticmethod
    def _utf16_from(data: bytes, offset: int) -> str:
        units: list[int] = []
        i = offset
        while i + 1 < len(data):
            unit = struct.unpack_from("<H", data, i)[0]
            if unit == 0:
                break
            units.append(unit)
            i += 2
        return "".join(chr(u) for u in units)

    def __enter__(self) -> "PtpIpCamera":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
