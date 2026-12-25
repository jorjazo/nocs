package io.github.jorjazo.nocs

import okhttp3.Request
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** What a box says of itself (`GET /api/health`), which tells a NOCS box from anything else. */
data class Health(val name: String, val version: String) {
    companion object {
        fun parse(text: String): Health? = try {
            val json = JSONObject(text)
            if (json.optString("status") != "ok") null
            else Health(json.optString("name").ifEmpty { "NOCS" }, json.getString("version"))
        } catch (_: JSONException) {
            null
        }

        /**
         * The box at `url`, as it is opened: where its page goes (a box on a tailnet with
         * HTTPS on sends `http://` to `https://`, and its pairing belongs there), named
         * by its health. Blocks: call it off the main thread.
         */
        fun box(url: String): Box? {
            val health = fetch(url) ?: return null
            val request = Request.Builder().url("$url/").header("User-Agent", Http.userAgent()).build()
            val opened = try {
                LocalNetwork.client(url).newCall(request).execute().use { Address.origin(it.request.url.toString()) }
            } catch (_: IOException) {
                null
            }
            val same = opened != null && Address.host(opened) == Address.host(url)
            return Box(if (same) opened!! else url, health.name)
        }

        /** Blocks: call it off the main thread. */
        fun fetch(url: String): Health? {
            val client = LocalNetwork.client(url).newBuilder().callTimeout(6, TimeUnit.SECONDS).build()
            val request = Request.Builder().url("$url/api/health").header("User-Agent", Http.userAgent()).build()
            return try {
                client.newCall(request).execute().use { response ->
                    if (response.isSuccessful) parse(response.body.string()) else null
                }
            } catch (_: IOException) {
                null
            } catch (_: IllegalArgumentException) {
                null
            }
        }
    }
}
