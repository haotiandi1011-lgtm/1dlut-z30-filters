package com.z30tone.writer.usb

import android.content.Context
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbManager
import com.z30tone.writer.core.Payload
import com.z30tone.writer.core.Slots
import com.z30tone.writer.data.BackupStore
import com.z30tone.writer.data.PtpIdentityStore
import java.io.File

/**
 * 把「一次会话」封装成几个动作：连、读槽位、写槽位（含备份与读回校验）。
 * 所有方法都是阻塞的，调用方负责放到 IO 线程。
 *
 * USB 与 Wi‑Fi 只在「怎么连」和「槽位号怎么映射」上不同；
 * 备份、覆盖守卫、写入、读回逐字节校验全部共用，不各写一份。
 */
class CameraController(private val context: Context) {

    private var ptp: CameraTransport? = null

    /**
     * Wi‑Fi 下 C1..C9 对应的实际槽位号；USB 下为 null（C1..C9 就是 0xC9..0xD1）。
     * 界面始终只用逻辑槽位，由 [physical] 翻译。
     */
    private var slotIds: List<Int>? = null

    private val backups = BackupStore(context)

    val connected: Boolean get() = ptp != null

    fun connect(manager: UsbManager, device: UsbDevice, log: (String) -> Unit = {}) {
        disconnect()
        ptp = try {
            UsbPtp.open(manager, device, log, resetFirst = true)
        } catch (first: PtpException) {
            log("握手失败：${first.message}")
            log("歇 0.8 秒后换一种方式重试（跳过 Class Reset）")
            // 桌面端的记录里这个握手本来就要重试几轮才成，节奏照抄。
            Thread.sleep(800)
            disconnect()
            try {
                UsbPtp.open(manager, device, log, resetFirst = false)
            } catch (second: PtpException) {
                log("第二种方式也失败：${second.message}")
                throw second
            }
        }
        slotIds = null
    }

    /**
     * 连相机 Wi‑Fi。身份必须是「首次生成后固定」的那一份。
     * 连上后立刻扫描自定义槽位，把 0xD0 起的实际编号映射成 C1..C9。
     */
    fun connectWifi(
        identity: PtpIdentityStore.Identity,
        host: String = PtpIpProtocol.DEFAULT_HOST,
        port: Int = PtpIpProtocol.DEFAULT_PORT,
        log: (String) -> Unit = {},
    ) {
        disconnect()
        val client = PtpIpClient(identity.hostId, identity.hostName, log)
        try {
            client.connect(host, port)
            val name = client.handshake()
            log("相机：$name")
            client.openSession()
            val ids = client.slotIds()
            ptp = client
            slotIds = ids
        } catch (e: Exception) {
            runCatching { client.close() }
            throw e
        }
    }

    fun disconnect() {
        runCatching { ptp?.close() }
        ptp = null
        slotIds = null
    }

    private fun camera(): CameraTransport = ptp ?: throw PtpException("还没连上相机")

    /** 逻辑槽位（0xC9..0xD1）→ 本次连接的实际槽位。 */
    private fun physical(slot: Int): Int {
        val map = slotIds ?: return slot
        val index = slot - Slots.FIRST
        return map.getOrNull(index) ?: throw PtpException(
            "Wi-Fi 下没有 ${Slots.label(slot)} 这个槽位（只发现 ${map.size} 个自定义槽）"
        )
    }

    /** 读一个槽位。空槽位可能返回 0 字节或报错，两种都按「空」处理。 */
    fun readSlot(slot: Int): ByteArray? {
        val raw = camera().readSlot(physical(slot))
        return raw.takeIf { it.isNotEmpty() }
    }

    class WriteOutcome(
        val slot: Int,
        val written: Int,
        val readback: ByteArray,
        val diff: Payload.Diff,
        val backup: File?,
        val backupFailed: Boolean,
    ) {
        val verified: Boolean get() = diff.identical
    }

    /**
     * 写槽位。顺序固定：先备份 → 再写 → 立刻读回逐字节比对。
     * 任何一步失败都向上抛，由界面显示原因；不做「自动重试」这种看不见的动作。
     */
    fun write(slot: Int, payload: ByteArray, hadContent: Boolean): WriteOutcome {
        val camera = camera()
        val sid = physical(slot)

        var backup: File? = null
        var backupFailed = false
        try {
            val existing = camera.readSlot(sid)
            if (existing.isNotEmpty()) {
                // 备份按逻辑槽位记，这样 USB / Wi-Fi 之间切换后还能找到同一份。
                backup = backups.save(slot, existing)
            }
        } catch (e: Exception) {
            // 原槽位读不出来：如果界面认为它有内容，就得如实告诉用户「没能备份」。
            backupFailed = hadContent
        }

        camera.writeSlot(sid, payload)

        val readback = camera.readSlot(sid)
        return WriteOutcome(
            slot = slot,
            written = payload.size,
            readback = readback,
            diff = Payload.diff(payload, readback),
            backup = backup,
            backupFailed = backupFailed,
        )
    }
}
