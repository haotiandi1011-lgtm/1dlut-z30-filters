package com.z30tone.writer.usb

/**
 * 相机写入通道的公共接口。
 *
 * USB（[UsbPtp]）和 Wi‑Fi（[PtpIpClient]）都只做三件事：
 * 读槽位、写槽位、关会话。备份、覆盖守卫、读回校验都在 [CameraController] 里，
 * 两条通道共用同一套逻辑，不各写一份。
 */
interface CameraTransport {
    /** 0x90CC：读槽位原始载荷。空槽可能返回 0 字节。 */
    fun readSlot(slot: Int): ByteArray

    /** 0x90CD：写 614 字节载荷。调用方必须先备份、先确认目标槽位。 */
    fun writeSlot(slot: Int, payload: ByteArray)

    fun close()

    /**
     * Wi‑Fi 下自定义槽位的实际编号，按 C1..C9 顺序返回。
     *
     * USB 返回 null，表示 C1..C9 就是 0xC9..0xD1。
     * Wi‑Fi 与 USB 是同一套编号：C1..C9 = 0xC9..0xD1。
     * 0xC9–0xCF 返回 36 字节是 C1–C7 的「仅参数」形态，不是内置描述符；
     * 0xD0/0xD1 可能是 614 字节（C8/C9）。不能按 614 筛选。
     * 由 [CameraController] 统一做逻辑槽位到物理槽位的映射，界面不用知道这些。
     */
    fun slotIds(): List<Int>? = null
}

/** 连接方式。 */
enum class CameraChannel { USB, WIFI }
