package io.github.jorjazo.nocs

import org.json.JSONException
import org.json.JSONObject

/** A notice from the box (server/src/nocs/notices: `Notice` in api/schemas.py). */
data class Notice(
    val id: Int,
    val kind: String,
    val name: String? = null,
    val role: String? = null,
    val target: String? = null,
    val frameType: String? = null,
    val filter: String? = null,
    val exposure: Double? = null,
    val count: Int? = null,
    val outcome: String? = null,
    val dawn: Boolean = false,
    val error: String? = null,
    val free: Long? = null,
) {
    /** Problems ring louder than the night's events. */
    val alert: Boolean
        get() = when (kind) {
            "guiding_lost", "device_lost", "storage_low", "storage_error" -> true
            "exposure_done" -> error != null
            "sequence_ended", "plan_ended" -> outcome == "failed"
            else -> false
        }

    /** The setting that turns it on or off (res/xml/preferences.xml). */
    val setting: String
        get() = when (kind) {
            "storage_low", "storage_error" -> "notify_storage"
            else -> "notify_$kind"
        }
}

/** What the box sends on /api/notices. */
sealed interface NoticesMessage {
    data class Status(val boot: String, val activity: Set<String>) : NoticesMessage
    data class Told(val notice: Notice) : NoticesMessage
    data object Ping : NoticesMessage
    data object Unknown : NoticesMessage
}

object NoticesProtocol {
    fun parse(text: String): NoticesMessage = try {
        val json = JSONObject(text)
        when (json.optString("type")) {
            "status" -> {
                val activity = json.getJSONArray("activity")
                NoticesMessage.Status(
                    json.getString("boot"),
                    (0 until activity.length()).map { activity.getString(it) }.toSet(),
                )
            }
            "notice" -> NoticesMessage.Told(notice(json.getJSONObject("notice")))
            "ping" -> NoticesMessage.Ping
            else -> NoticesMessage.Unknown
        }
    } catch (_: JSONException) {
        NoticesMessage.Unknown
    }

    /** The first message: the boot and the last notice the app holds, to get what it missed. */
    fun hello(boot: String?, after: Int?): String = JSONObject()
        .put("type", "hello")
        .put("boot", boot ?: JSONObject.NULL)
        .put("after", after ?: JSONObject.NULL)
        .toString()

    private fun notice(json: JSONObject) = Notice(
        id = json.getInt("id"),
        kind = json.getString("kind"),
        name = json.text("name"),
        role = json.text("role"),
        target = json.text("target"),
        frameType = json.text("frame_type"),
        filter = json.text("filter"),
        exposure = if (json.isNull("exposure")) null else json.optDouble("exposure"),
        count = if (json.isNull("count")) null else json.optInt("count"),
        outcome = json.text("outcome"),
        dawn = json.optBoolean("dawn", false),
        error = json.text("error"),
        free = if (json.isNull("free")) null else json.optLong("free"),
    )

    private fun JSONObject.text(key: String): String? = if (isNull(key)) null else optString(key)
}
