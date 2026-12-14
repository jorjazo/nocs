package io.github.jorjazo.nocs

import android.content.Context
import androidx.core.content.edit
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject

/** A box the app knows: its address and its name. */
data class Box(val url: String, val name: String)

/** The boxes opened before, the last one first. */
class BoxStore(context: Context) {
    private val prefs = context.getSharedPreferences("boxes", Context.MODE_PRIVATE)

    fun all(): List<Box> = try {
        val list = JSONArray(prefs.getString(KEY, "[]"))
        (0 until list.length()).map { list.getJSONObject(it) }.map { Box(it.getString("url"), it.getString("name")) }
    } catch (_: JSONException) {
        emptyList()
    }

    val last: Box?
        get() = all().firstOrNull()

    /** Opened now: it goes first. */
    fun remember(box: Box) = save(listOf(box) + all().filter { it.url != box.url })

    fun forget(url: String) = save(all().filter { it.url != url })

    fun clear() = save(emptyList())

    private fun save(boxes: List<Box>) {
        val list = JSONArray()
        boxes.forEach { list.put(JSONObject().put("url", it.url).put("name", it.name)) }
        prefs.edit { putString(KEY, list.toString()) }
    }

    private companion object {
        const val KEY = "boxes"
    }
}
