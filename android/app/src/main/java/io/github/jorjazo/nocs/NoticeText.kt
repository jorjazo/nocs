package io.github.jorjazo.nocs

import android.content.Context
import java.util.Locale

/** A notice in the phone's language: a title and a line. */
object NoticeText {
    data class Shown(val title: String, val text: String?)

    fun of(context: Context, notice: Notice): Shown = with(context) {
        when (notice.kind) {
            "exposure_done" -> if (notice.error != null) {
                Shown(getString(R.string.notice_exposure_failed), notice.error)
            } else {
                Shown(getString(R.string.notice_exposure_done), frames(this, notice.count ?: 1, notice.exposure))
            }
            "group_done" -> Shown(getString(R.string.notice_group_done), group(this, notice))
            "sequence_ended", "plan_ended" -> ended(this, notice)
            "guiding_lost" -> Shown(getString(R.string.notice_guiding_lost), getString(R.string.notice_guiding_lost_body))
            "device_lost" -> if (notice.role == null) {
                Shown(getString(R.string.notice_indi_lost), getString(R.string.notice_indi_lost_body))
            } else {
                val what = role(this, notice.role)
                Shown(getString(R.string.notice_device_lost, what), listOfNotNull(notice.name, notice.error).joinToString(": "))
            }
            "storage_low" -> Shown(
                getString(R.string.notice_storage_low),
                getString(R.string.notice_storage_low_body, notice.name ?: "", gigabytes(this, notice.free ?: 0)),
            )
            "storage_error" -> Shown(getString(R.string.notice_storage_error), notice.error)
            "dawn" -> Shown(getString(R.string.notice_dawn), getString(R.string.notice_dawn_body))
            else -> Shown(notice.kind, null)
        }
    }

    private fun ended(context: Context, notice: Notice): Shown {
        val plan = notice.kind == "plan_ended"
        val failed = notice.outcome == "failed"
        val title = context.getString(
            when {
                plan && failed -> R.string.notice_plan_failed
                plan -> R.string.notice_plan_completed
                failed -> R.string.notice_sequence_failed
                else -> R.string.notice_sequence_completed
            },
        )
        val name = notice.name ?: ""
        val text = when {
            failed -> listOf(name, notice.error ?: "").filter { it.isNotEmpty() }.joinToString(": ")
            notice.dawn -> context.getString(R.string.notice_at_dawn, name)
            else -> name
        }
        return Shown(title, text)
    }

    private fun group(context: Context, notice: Notice): String {
        val kind = when (notice.frameType) {
            "dark" -> context.getString(R.string.frame_dark)
            "flat" -> context.getString(R.string.frame_flat)
            "bias" -> context.getString(R.string.frame_bias)
            else -> notice.target
        }
        val count = notice.count ?: 0
        return listOfNotNull(kind, notice.filter, frames(context, count, notice.exposure)).joinToString(" · ")
    }

    private fun frames(context: Context, count: Int, exposure: Double?): String {
        val seconds = exposure?.let { context.getString(R.string.seconds, number(it)) }
        return when {
            seconds == null -> count.toString()
            count > 1 -> context.getString(R.string.frames_of, count, seconds)
            else -> seconds
        }
    }

    private fun number(value: Double): String =
        if (value == Math.rint(value)) value.toLong().toString() else String.format(Locale.getDefault(), "%.2g", value)

    private fun gigabytes(context: Context, bytes: Long) = context.getString(R.string.gigabytes, bytes / 1e9)

    fun role(context: Context, role: String): String {
        val name = when (role) {
            "main_camera" -> R.string.role_main_camera
            "guide_camera" -> R.string.role_guide_camera
            "mount" -> R.string.role_mount
            "focuser" -> R.string.role_focuser
            "filter_wheel" -> R.string.role_filter_wheel
            "power" -> R.string.role_power
            "weather" -> R.string.role_weather
            else -> return role
        }
        return context.getString(name)
    }

    fun activity(context: Context, activity: Set<String>): String = listOf(
        "sequence" to R.string.activity_sequence,
        "plan" to R.string.activity_plan,
        "guiding" to R.string.activity_guiding,
        "exposure" to R.string.activity_exposure,
    ).filter { it.first in activity }.joinToString(", ") { context.getString(it.second) }
}
