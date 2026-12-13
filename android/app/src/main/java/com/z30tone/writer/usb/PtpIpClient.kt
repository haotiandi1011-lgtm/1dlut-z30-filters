package com.z30tone.writer.usb

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.util.Locale
import kotlin.random.Random

/**
 * Wi‑Fi（相机热点）下的 PTP/IP 客户端，照着 `ios/.../PtpIpClient.swift` 的结构移植。
 *
 * 相机的一条网络配置文件只记住「第一个连上它的主机」。所以主机 ID 不能每次连接都换，
 * 必须由 [com.z30tone.writer.data.PtpIdentityStore] 首次生成后固定下来。
 *
 * 槽位编号与 USB 相同：C1..C9 = 0xC9..0xD1。
 * 0xC9–0xCF 返回 36 字节是 C1–C7 的「仅参数」形态，不是内置描述符；
 * 0xD0/0xD1 可能是 614 字节（C8/C9）。
 */
class PtpIpClient(
    private val hostId: ByteArray,
    private val hostName: String,
    private val log: (String) -> Unit = {},
    /** 单测里关掉，避免为事件通道再开一条连接。产品路径保持开启。 */
    private val openEvents: Boolean = true,
) : CameraTransport {

    private var socket: Socket? = null
    private var eventSocket: Socket? = null
    private var input: InputStream? = null
    private var output: OutputStream? = null

    private var host: String = PtpIpProtocol.DEFAULT_HOST
    private var port: Int = PtpIpProtocol.DEFAULT_PORT

    private var connectionNumber: Int = 1
    private var transactionId: Int = 1

    var cameraName: String = ""
        private set
    var cameraId: String = ""
        private set

    // -- 生命周期 -----------------------------------------------------------

    fun connect(
        host: String = PtpIpProtocol.DEFAULT_HOST,
        port: Int = PtpIpProtocol.DEFAULT_PORT,
        timeoutMs: Int = 8000,
    ) {
        close()
        try {
            val s = Socket()
            s.tcpNoDelay = true
            s.connect(InetSocketAddress(host, port), timeoutMs)
            s.soTimeout = timeoutMs
            socket = s
            input = s.getInputStream()
            output = s.getOutputStream()
            this.host = host
            this.port = port
            log("TCP 已连接 $host:$port")
        } catch (e: Exception) {
            close()
            throw PtpException(
                "连接 $host:$port 失败：${e.message ?: e.javaClass.simpleName}。" +
                    "确认手机已加入相机热点，且相机停在「连接到计算机」"
            )
        }
    }

    /** Init Command Request / Ack。返回相机名。 */
    fun handshake(): String {
        val conn = Random.nextInt(1, Int.MAX_VALUE)
        sendPacket(PtpIpProtocol.initRequest(hostId, hostName, conn))
        log("→ Init Command Request")
        val (type, body) = receivePacket()

        if (type == PtpIpProtocol.TYPE_INIT_FAIL) {
            val reason = PtpIpProtocol.readU32(body, 4)
            throw PtpException(
                "相机拒绝握手（Init_Fail，原因 $reason）：这条网络配置文件已经被另一台主机认领。\n" +
                    "请在相机上删除它，重新走「新建配置文件 → 直接连接到计算机」；" +
                    "不要先用 WTU 配对，也不要在后台留着 WTU / NkPtpipStorage。"
            )
        }
        if (type != PtpIpProtocol.TYPE_INIT_COMMAND_ACK) {
            throw PtpException("期望 Init_Ack(2)，收到包类型 $type")
        }
        if (body.size < 24) throw PtpException("Init_Ack 太短：${body.size} 字节")

        connectionNumber = PtpIpProtocol.readU32(body, 4)
        cameraId = PtpIpProtocol.hex(body.copyOfRange(8, 24))
        cameraName = PtpIpProtocol.utf16String(body, 24)
        log("← Init_Ack：连接号 $connectionNumber，相机「$cameraName」")

        if (openEvents) openEventChannel()
        return cameraName
    }

    /** 事件通道：另开一条 TCP 发 Init_Event_Request。失败不影响主通道。 */
    private fun openEventChannel() {
        runCatching {
            val s = Socket()
            s.connect(InetSocketAddress(host, port), 3000)
            s.soTimeout = 3000
            val out = s.getOutputStream()
            out.write(PtpIpProtocol.packet(PtpIpProtocol.initEventRequest(connectionNumber)))
            out.flush()
            val inp = s.getInputStream()
            val total = PtpIpProtocol.readU32(readExact(inp, 4), 0)
            val body = readExact(inp, total - 4)
            if (PtpIpProtocol.readU32(body, 0) == PtpIpProtocol.TYPE_INIT_EVENT_ACK) {
                eventSocket = s
                log("← 事件通道已建立")
            } else {
                s.close()
                log("← 事件通道被拒，继续用主通道")
            }
        }.onFailure { log("← 事件通道失败（${it.message}），继续用主通道") }
    }

    fun openSession() {
        var (code, _) = transact(PtpIpProtocol.OP_OPEN_SESSION, intArrayOf(1))
        if (code == PtpIpProtocol.RC_SESSION_ALREADY_OPEN) {
            log("会话已开，先关再开")
            transact(PtpIpProtocol.OP_CLOSE_SESSION)
            code = transact(PtpIpProtocol.OP_OPEN_SESSION, intArrayOf(1)).first
        }
        if (code != PtpIpProtocol.RC_OK) throw PtpException(describe(code), code)
        log("会话已建立")
    }

    // -- 业务 ---------------------------------------------------------------

    override fun readSlot(slot: Int): ByteArray {
        val (code, data) = transact(
            PtpIpProtocol.OP_GET_PICT_CTRL,
            intArrayOf(slot, 0),
            expectData = true,
        )
        if (code != PtpIpProtocol.RC_OK) throw PtpException("读槽位 0x%02X 失败：%s".format(Locale.US, slot, describe(code)), code)
        return data
    }

    override fun writeSlot(slot: Int, payload: ByteArray) {
        require(payload.size == PtpIpProtocol.PAYLOAD_SIZE) {
            "载荷必须是 614 字节，实际 ${payload.size}"
        }
        val (code, _) = transact(
            PtpIpProtocol.OP_SET_PICT_CTRL,
            intArrayOf(slot, 0),
            dataOut = payload,
        )
        if (code != PtpIpProtocol.RC_OK) throw PtpException("写槽位 0x%02X 失败：%s".format(Locale.US, slot, describe(code)), code)
    }

    /**
     * Wi‑Fi 下 C1..C9 的物理槽位：0xC9..0xD1，与 USB 同一套编号。
     *
     * 0xC9–0xCF 返回 36 字节是 C1–C7 的「仅参数」形态（名字如 STANDARD-02），
     * 不是内置影调描述符；0xD0/0xD1 可能是 614 字节（C8/C9）。
     * **不能按“是否 614 字节”筛选**，否则 C1–C7 会被漏掉。
     *
     * 也不要拿 DeviceInfo 的操作码表判断能不能写：未认领的配置下它只返回
     * 351 字节 / 5 个操作码，但读写照样可用（真机实测）。
     */
    override fun slotIds(): List<Int> =
        (PtpIpProtocol.CUSTOM_SLOT_FIRST..PtpIpProtocol.CUSTOM_SLOT_LAST).toList()

    // -- 事务 ---------------------------------------------------------------

    private fun transact(
        opCode: Int,
        params: IntArray = IntArray(0),
        dataOut: ByteArray? = null,
        expectData: Boolean = false,
    ): Pair<Int, ByteArray> {
        val txn = transactionId
        transactionId += 1
        val phase = when {
            dataOut != null -> 2
            expectData -> 3
            else -> 1
        }

        sendPacket(PtpIpProtocol.operationRequest(opCode, txn, params, phase))
        if (dataOut != null) {
            sendPacket(PtpIpProtocol.startData(txn, dataOut.size))
            // 关键：载荷放 EndData，不要用 Data 包（会被相机回 0x201F）
            sendPacket(PtpIpProtocol.endData(txn, dataOut))
        }

        val collected = ByteArrayOutputStream()
        while (true) {
            val (type, body) = receivePacket()
            when (type) {
                PtpIpProtocol.TYPE_OPERATION_RESPONSE -> {
                    val code = PtpIpProtocol.readU16(body, 4)
                    val rtxn = PtpIpProtocol.readU32(body, 6)
                    if (rtxn != txn) continue
                    return code to collected.toByteArray()
                }
                PtpIpProtocol.TYPE_START_DATA -> continue
                PtpIpProtocol.TYPE_DATA, PtpIpProtocol.TYPE_END_DATA -> {
                    val rtxn = PtpIpProtocol.readU32(body, 4)
                    if (rtxn != txn) continue
                    if (body.size > 8) collected.write(body, 8, body.size - 8)
                }
                PtpIpProtocol.TYPE_EVENT -> continue
                else -> log("忽略包类型 $type")
            }
        }
    }

    // -- 收发 ---------------------------------------------------------------

    private fun sendPacket(body: ByteArray) {
        val out = output ?: throw PtpException("尚未连接相机")
        try {
            out.write(PtpIpProtocol.u32(body.size + 4))
            out.write(body)
            out.flush()
        } catch (e: IOException) {
            throw PtpException("发送失败：${e.message ?: e.javaClass.simpleName}")
        }
    }

    private fun receivePacket(): Pair<Int, ByteArray> {
        val inp = input ?: throw PtpException("尚未连接相机")
        val total = PtpIpProtocol.readU32(readExact(inp, 4), 0)
        if (total < 4 || total > 8 * 1024 * 1024) throw PtpException("包长度异常：$total")
        val body = readExact(inp, total - 4)
        val type = if (body.size >= 4) PtpIpProtocol.readU32(body, 0) else -1
        return type to body
    }

    private fun readExact(inp: InputStream, count: Int): ByteArray {
        val out = ByteArray(count)
        var offset = 0
        while (offset < count) {
            val n = try {
                inp.read(out, offset, count - offset)
            } catch (e: SocketTimeoutException) {
                throw PtpException("相机没有响应（超时）。确认相机没熄屏、且仍停在「连接到计算机」")
            } catch (e: IOException) {
                throw PtpException("接收失败：${e.message ?: e.javaClass.simpleName}")
            }
            if (n < 0) throw PtpException("相机断开了连接")
            offset += n
        }
        return out
    }

    override fun close() {
        val s = socket
        if (s != null) {
            runCatching {
                val old = s.soTimeout
                try {
                    s.soTimeout = 800
                    val txn = transactionId
                    transactionId += 1
                    sendPacket(PtpIpProtocol.operationRequest(PtpIpProtocol.OP_CLOSE_SESSION, txn))
                    runCatching { receivePacket() }
                } finally {
                    runCatching { s.soTimeout = old }
                }
            }
        }
        runCatching { eventSocket?.close() }
        runCatching { socket?.close() }
        eventSocket = null
        socket = null
        input = null
        output = null
    }

    private fun describe(code: Int): String =
        "相机返回 0x%04X：%s".format(Locale.US, code, ERROR_TEXT[code] ?: "未知错误")

    companion object {
        private val ERROR_TEXT = mapOf(
            0x2003 to "会话未打开",
            0x2005 to "不支持该操作",
            0x2006 to "不支持该参数",
            0x200F to "访问被拒",
            0x2019 to "设备忙",
            0x201E to "会话已打开",
            0x201F to "事务被取消",
        )
    }
}
