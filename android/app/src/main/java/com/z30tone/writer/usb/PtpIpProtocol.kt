package com.z30tone.writer.usb

import java.io.ByteArrayOutputStream
import java.security.SecureRandom
import java.util.Locale

/**
 * PTP/IP 的纯字节编解码（不碰 socket，方便 JVM 单测）。
 *
 * 协议事实来自 2026-11-22 的 Z30 真机抓包（固件 V1.20）：
 *
 *   帧 = 4 字节小端总长（含自身）+ 包体
 *   Init 请求 = 类型4(=1) + 连接号4 + 主机ID12 + UTF-16名 + NUL + 版本4
 *               （抓包里 56 字节是因为 WTU 的主机名恰好 15 个字符，长度不是固定值）
 *   Init 应答 = 类型4(=2) + 连接号4 + 相机ID16 + 名字 + 版本
 *   操作请求 = 类型4(=6) + DataPhaseInfo4 + 操作码2 + 事务号4 + 参数4*n
 *   写 0x90CD 必须 StartData(9) + EndData(12，载荷)；用 Data(10) 带载荷会回 0x201F
 */
object PtpIpProtocol {

    const val DEFAULT_HOST = "192.168.1.1"
    const val DEFAULT_PORT = 15740

    const val TYPE_INIT_COMMAND_REQUEST = 1
    const val TYPE_INIT_COMMAND_ACK = 2
    const val TYPE_INIT_EVENT_REQUEST = 3
    const val TYPE_INIT_EVENT_ACK = 4
    const val TYPE_INIT_FAIL = 5
    const val TYPE_OPERATION_REQUEST = 6
    const val TYPE_OPERATION_RESPONSE = 7
    const val TYPE_EVENT = 8
    const val TYPE_START_DATA = 9
    const val TYPE_DATA = 10
    const val TYPE_END_DATA = 12

    const val OP_OPEN_SESSION = 0x1002
    const val OP_CLOSE_SESSION = 0x1003
    const val OP_GET_PICT_CTRL = 0x90CC
    const val OP_SET_PICT_CTRL = 0x90CD

    const val RC_OK = 0x2001
    const val RC_SESSION_ALREADY_OPEN = 0x201E

    const val PAYLOAD_SIZE = 614

    // Wi-Fi 下自定义槽位与 USB 同一套编号：C1..C9 = 0xC9..0xD1。
    // 0xC9–0xCF 返回 36 字节是 C1–C7 的「仅参数」形态，不是内置描述符。
    const val CUSTOM_SLOT_FIRST = 0xC9
    const val CUSTOM_SLOT_LAST = 0xD1

    fun u16(value: Int): ByteArray = byteArrayOf(
        (value and 0xFF).toByte(),
        ((value shr 8) and 0xFF).toByte(),
    )

    fun u32(value: Int): ByteArray = byteArrayOf(
        (value and 0xFF).toByte(),
        ((value shr 8) and 0xFF).toByte(),
        ((value shr 16) and 0xFF).toByte(),
        ((value shr 24) and 0xFF).toByte(),
    )

    fun u64(value: Long): ByteArray = ByteArray(8) { i ->
        ((value shr (8 * i)) and 0xFF).toByte()
    }

    fun packet(body: ByteArray): ByteArray = u32(body.size + 4) + body

    fun initRequest(hostId: ByteArray, hostName: String, connectionNumber: Int): ByteArray {
        require(hostId.size == 12) { "主机 ID 必须是 12 字节，实际 ${hostId.size}" }
        require(hostName.isNotEmpty()) { "主机名不能为空" }
        val name = hostName.toByteArray(Charsets.UTF_16LE)
        return ByteArrayOutputStream().apply {
            write(u32(TYPE_INIT_COMMAND_REQUEST))
            write(u32(connectionNumber))
            write(hostId)
            write(name)
            write(byteArrayOf(0, 0))
            write(u32(0x00010000))
        }.toByteArray()
    }

    fun initEventRequest(connectionNumber: Int): ByteArray =
        u32(TYPE_INIT_EVENT_REQUEST) + u32(connectionNumber)

    fun operationRequest(
        opCode: Int,
        transaction: Int,
        params: IntArray = IntArray(0),
        dataPhase: Int = 1,
    ): ByteArray {
        val out = ByteArrayOutputStream()
        out.write(u32(TYPE_OPERATION_REQUEST))
        out.write(u32(dataPhase))
        out.write(u16(opCode))
        out.write(u32(transaction))
        params.forEach { out.write(u32(it)) }
        return out.toByteArray()
    }

    fun startData(transaction: Int, total: Int): ByteArray =
        u32(TYPE_START_DATA) + u32(transaction) + u64(total.toLong())

    fun endData(transaction: Int, payload: ByteArray): ByteArray =
        u32(TYPE_END_DATA) + u32(transaction) + payload

    fun readU16(src: ByteArray, offset: Int): Int {
        if (offset + 1 >= src.size) return 0
        return (src[offset].toInt() and 0xFF) or ((src[offset + 1].toInt() and 0xFF) shl 8)
    }

    fun readU32(src: ByteArray, offset: Int): Int {
        if (offset + 3 >= src.size) return 0
        return (src[offset].toInt() and 0xFF) or
            ((src[offset + 1].toInt() and 0xFF) shl 8) or
            ((src[offset + 2].toInt() and 0xFF) shl 16) or
            ((src[offset + 3].toInt() and 0xFF) shl 24)
    }

    /** 12 字节随机主机 ID。只在首次安装时用一次，之后必须固定。 */
    fun randomHostId(): ByteArray = ByteArray(12).also { SecureRandom().nextBytes(it) }

    /** 主机名保持 ASCII，避免相机端显示乱码。
     *
     * 固定 15 个字符（`Z30TONE-` + 7 位十六进制），让 Init 请求正好 56 字节，
     * 与 WTU 抓包长度一致；协议允许变长，但少一个变量少一份风险。
     */
    fun hostNameFor(hostId: ByteArray): String {
        val suffix = hex(hostId.takeLast(4).toByteArray()).uppercase().take(7)
        return "Z30TONE-$suffix"
    }

    /** Init_Ack 里的相机名：UTF-16LE 到 NUL 为止。 */
    fun utf16String(data: ByteArray, offset: Int): String {
        val out = StringBuilder()
        var i = offset
        while (i + 1 < data.size) {
            val unit = readU16(data, i)
            if (unit == 0) break
            out.append(unit.toChar())
            i += 2
        }
        return out.toString()
    }

    fun hex(data: ByteArray): String =
        data.joinToString("") { String.format(Locale.US, "%02x", it.toInt() and 0xFF) }
}
