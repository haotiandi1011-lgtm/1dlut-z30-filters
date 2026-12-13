package com.z30tone.writer.data

import android.content.Context
import com.z30tone.writer.usb.PtpIpProtocol

/**
 * 相机 Wi‑Fi 的主机身份：首次生成一次，之后固定。
 *
 * 相机的一条网络配置文件只记住「第一个连上它的主机」。如果每次连接都换 ID，
 * 第二次起就会被 Init_Fail。所以这里用独立的 SharedPreferences（`z30_ptpip`）
 * 持久化，系统升级、应用更新都会保留；卸载重装会换身份，需要在相机上新建配置文件。
 */
class PtpIdentityStore(context: Context) {

    data class Identity(val hostId: ByteArray, val hostName: String) {
        val hostIdHex: String
            get() = hostId.joinToString("") { "%02x".format(it.toInt() and 0xFF) }
    }

    private val prefs = context.getSharedPreferences("z30_ptpip", Context.MODE_PRIVATE)

    fun loadOrCreate(): Identity {
        peek()?.let { return it }

        val hostId = PtpIpProtocol.randomHostId()
        val hostName = PtpIpProtocol.hostNameFor(hostId)
        prefs.edit()
            .putString(KEY_HOST_ID, PtpIpProtocol.hex(hostId))
            .putString(KEY_HOST_NAME, hostName)
            .apply()
        return Identity(hostId, hostName)
    }

    /** 只读；没有或坏了返回 null，不创建。 */
    fun peek(): Identity? {
        val hex = prefs.getString(KEY_HOST_ID, null) ?: return null
        val name = prefs.getString(KEY_HOST_NAME, null) ?: return null
        if (!HEX_RE.matches(hex) || !NAME_RE.matches(name)) return null
        return Identity(hex.chunked(2).map { it.toInt(16).toByte() }.toByteArray(), name)
    }

    companion object {
        private const val KEY_HOST_ID = "host_id"
        private const val KEY_HOST_NAME = "host_name"
        private val HEX_RE = Regex("^[0-9a-fA-F]{24}$")
        private val NAME_RE = Regex("^[\\x20-\\x7E]{1,30}$")
    }
}
