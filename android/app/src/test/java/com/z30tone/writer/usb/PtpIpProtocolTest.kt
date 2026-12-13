package com.z30tone.writer.usb

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.EOFException
import java.io.InputStream
import java.net.InetAddress
import java.net.ServerSocket

/**
 * PTP/IP 纯协议与客户端往返测试。
 *
 * 协议事实来自 2026-11-22 的 Z30 真机抓包；这里用本机 ServerSocket 假扮相机，
 * 验证 Init → OpenSession → 扫槽位 → 读 → 写（StartData + EndData）→ 关闭。
 * 不依赖 Android framework，纯 JVM 可跑。
 */
class PtpIpProtocolTest {

    @Test
    fun initRequestLengthFollowsHostName() {
        val hostId = ByteArray(12) { it.toByte() }
        val name = "Z30TONE-ABCD"
        val body = PtpIpProtocol.initRequest(hostId, name, 0x11223344)

        val nameBytes = name.toByteArray(Charsets.UTF_16LE)
        assertEquals(8 + 12 + nameBytes.size + 2 + 4, body.size)
        assertEquals(1, PtpIpProtocol.readU32(body, 0))
        assertEquals(0x11223344, PtpIpProtocol.readU32(body, 4))
        assertArrayEquals(hostId, body.copyOfRange(8, 20))
        assertArrayEquals(nameBytes, body.copyOfRange(20, 20 + nameBytes.size))
        assertEquals(0, body[20 + nameBytes.size].toInt())
        assertEquals(0, body[20 + nameBytes.size + 1].toInt())
        assertEquals(0x00010000, PtpIpProtocol.readU32(body, 22 + nameBytes.size))

        // 15 字符名 → Init 请求正好 56 字节
        assertEquals(56, PtpIpProtocol.initRequest(hostId, "Z30TONE-ABCDEFG", 1).size)
    }

    @Test
    fun operationAndDataFramesMatchCapturedLayout() {
        val req = PtpIpProtocol.operationRequest(
            PtpIpProtocol.OP_SET_PICT_CTRL, 7, intArrayOf(0xD8, 0), dataPhase = 2,
        )
        assertEquals(6, PtpIpProtocol.readU32(req, 0))
        assertEquals(2, PtpIpProtocol.readU32(req, 4))
        assertEquals(0x90CD, PtpIpProtocol.readU16(req, 8))
        assertEquals(7, PtpIpProtocol.readU32(req, 10))
        assertEquals(0xD8, PtpIpProtocol.readU32(req, 14))
        assertEquals(0, PtpIpProtocol.readU32(req, 18))

        val start = PtpIpProtocol.startData(7, 614)
        assertEquals(16, start.size)
        assertEquals(9, PtpIpProtocol.readU32(start, 0))
        assertEquals(7, PtpIpProtocol.readU32(start, 4))
        assertEquals(614L, (0 until 8).fold(0L) { acc, i ->
            acc or ((start[8 + i].toLong() and 0xFF) shl (8 * i))
        })

        val payload = ByteArray(614) { 0x5A }
        val end = PtpIpProtocol.endData(7, payload)
        assertEquals(8 + 614, end.size)
        assertEquals(12, PtpIpProtocol.readU32(end, 0))
        assertEquals(7, PtpIpProtocol.readU32(end, 4))
        assertArrayEquals(payload, end.copyOfRange(8, end.size))
    }

    @Test
    fun randomIdentityIsTwelveBytesAndAsciiName() {
        val id = PtpIpProtocol.randomHostId()
        assertEquals(12, id.size)
        val name = PtpIpProtocol.hostNameFor(id)
        assertTrue(name.startsWith("Z30TONE-"))
        assertEquals(15, name.length)
        assertTrue(name.all { it.code in 0x20..0x7E })
        assertEquals(24, PtpIpProtocol.hex(id).length)
        // 15 字符名 → Init 请求正好 56 字节（与 WTU 抓包一致）
        assertEquals(56, PtpIpProtocol.initRequest(id, name, 1).size)
    }

    @Test
    fun clientRoundTripAgainstFakeCamera() {
        val hostId = PtpIpProtocol.randomHostId()
        val hostName = PtpIpProtocol.hostNameFor(hostId)
        val server = FakeCamera(hostName)
        server.start()
        try {
            val client = PtpIpClient(hostId, hostName, openEvents = false)
            client.connect("127.0.0.1", server.port, timeoutMs = 2000)
            assertEquals("Z30", client.handshake())
            client.openSession()

            // Wi-Fi 与 USB 同一套编号：C1..C9 = 0xC9..0xD1
            assertEquals((0xC9..0xD1).toList(), client.slotIds())

            assertArrayEquals(ByteArray(614), client.readSlot(0xD0))

            val newPayload = ByteArray(614) { 0x5A }
            client.writeSlot(0xD0, newPayload)
            assertArrayEquals(newPayload, server.payload)
            assertArrayEquals(newPayload, client.readSlot(0xD0))

            client.close()
            server.join(2000)
            assertTrue("假相机没有正常收尾", !server.isAlive)
            assertNull("假相机异常：${server.error}", server.error)
        } finally {
            server.closeQuietly()
        }
    }

    private class FakeCamera(private val expectedHostName: String) : Thread() {
        private val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val port: Int = server.localPort

        @Volatile
        var payload: ByteArray = ByteArray(614)

        @Volatile
        var error: Throwable? = null

        override fun run() {
            try {
                server.accept().use { conn ->
                    conn.soTimeout = 5000
                    val input = conn.getInputStream()
                    val output = conn.getOutputStream()

                    fun recv(): ByteArray {
                        val head = ByteArray(4)
                        readFully(input, head)
                        val total = PtpIpProtocol.readU32(head, 0)
                        require(total >= 4) { "包长度异常：$total" }
                        val body = ByteArray(total - 4)
                        readFully(input, body)
                        return body
                    }

                    fun send(body: ByteArray) {
                        output.write(PtpIpProtocol.u32(body.size + 4))
                        output.write(body)
                        output.flush()
                    }

                    fun response(code: Int, txn: Int): ByteArray =
                        PtpIpProtocol.u32(PtpIpProtocol.TYPE_OPERATION_RESPONSE) +
                            PtpIpProtocol.u16(code) + PtpIpProtocol.u32(txn)

                    val init = recv()
                    assertEquals(PtpIpProtocol.TYPE_INIT_COMMAND_REQUEST, PtpIpProtocol.readU32(init, 0))
                    assertEquals(
                        8 + 12 + expectedHostName.toByteArray(Charsets.UTF_16LE).size + 2 + 4,
                        init.size,
                    )

                    send(
                        PtpIpProtocol.u32(PtpIpProtocol.TYPE_INIT_COMMAND_ACK) +
                            PtpIpProtocol.u32(1) +
                            ByteArray(16) { it.toByte() } +
                            "Z30".toByteArray(Charsets.UTF_16LE) +
                            byteArrayOf(0, 0) +
                            PtpIpProtocol.u32(0x00010000)
                    )

                    loop@ while (true) {
                        val body = recv()
                        if (PtpIpProtocol.readU32(body, 0) != PtpIpProtocol.TYPE_OPERATION_REQUEST) break@loop
                        val opcode = PtpIpProtocol.readU16(body, 8)
                        val txn = PtpIpProtocol.readU32(body, 10)

                        when (opcode) {
                            PtpIpProtocol.OP_OPEN_SESSION -> send(response(PtpIpProtocol.RC_OK, txn))

                            PtpIpProtocol.OP_SET_PICT_CTRL -> {
                                val start = recv()
                                val end = recv()
                                assertEquals(PtpIpProtocol.TYPE_START_DATA, PtpIpProtocol.readU32(start, 0))
                                assertEquals(txn, PtpIpProtocol.readU32(start, 4))
                                assertEquals(PtpIpProtocol.TYPE_END_DATA, PtpIpProtocol.readU32(end, 0))
                                assertEquals(txn, PtpIpProtocol.readU32(end, 4))
                                payload = end.copyOfRange(8, end.size)
                                send(response(PtpIpProtocol.RC_OK, txn))
                            }

                            PtpIpProtocol.OP_GET_PICT_CTRL -> {
                                val slot = PtpIpProtocol.readU32(body, 14)
                                val data = if (slot in 0xD0..0xD8) payload else ByteArray(36) { 0x41 }
                                send(PtpIpProtocol.startData(txn, data.size))
                                send(PtpIpProtocol.endData(txn, data))
                                send(response(PtpIpProtocol.RC_OK, txn))
                            }

                            PtpIpProtocol.OP_CLOSE_SESSION -> {
                                send(response(PtpIpProtocol.RC_OK, txn))
                                break@loop
                            }

                            else -> send(response(0x2005, txn))
                        }
                    }
                }
            } catch (t: Throwable) {
                error = t
            } finally {
                runCatching { server.close() }
            }
        }

        fun closeQuietly() {
            runCatching { server.close() }
        }
    }
}

private fun readFully(input: InputStream, out: ByteArray) {
    var offset = 0
    while (offset < out.size) {
        val n = input.read(out, offset, out.size - offset)
        if (n < 0) throw EOFException("对端关闭")
        offset += n
    }
}
