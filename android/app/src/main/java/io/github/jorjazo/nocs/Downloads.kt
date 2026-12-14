package io.github.jorjazo.nocs

import android.content.ContentValues
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.WebView
import android.widget.Toast
import okhttp3.Request
import org.json.JSONObject
import java.io.IOException
import java.io.InputStream
import java.util.concurrent.Executors

/**
 * The page's downloads (frames, a session's report, a recording, the diagnostics), into
 * the phone's Downloads. The box's files are fetched in the app's own process, with
 * the pairing's cookie and over Wi-Fi for a local box (Android's download manager runs
 * outside it, and would go over mobile data on the box's own Wi-Fi); files the page
 * made itself (blob: and data: links) come through the bridge.
 */
class Downloads(context: Context) {
    private val context = context.applicationContext
    private val main = Handler(Looper.getMainLooper())
    private val work = Executors.newSingleThreadExecutor()

    fun start(web: WebView, url: String, userAgent: String, disposition: String?, mime: String?) {
        val name = URLUtil.guessFileName(url, disposition, mime)
        if (url.startsWith("blob:") || url.startsWith("data:")) {
            // Only the page can read its blob: read it there and hand it over.
            val script = """
                (async () => {
                  const blob = await (await fetch(${JSONObject.quote(url)})).blob();
                  const reader = new FileReader();
                  reader.onload = () => window.NocsAndroid.saveFile(
                    ${JSONObject.quote(name)}, blob.type || ${JSONObject.quote(mime ?: "")},
                    String(reader.result).split(',')[1] || '');
                  reader.readAsDataURL(blob);
                })();
            """.trimIndent()
            web.evaluateJavascript(script, null)
            return
        }
        toast(R.string.download_started, name)
        val cookie = CookieManager.getInstance().getCookie(url)
        work.execute {
            val saved = try {
                val request = Request.Builder().url(url).header("User-Agent", userAgent)
                    .apply { cookie?.let { header("Cookie", it) } }
                    .build()
                LocalNetwork.client(url).newBuilder().readTimeout(java.time.Duration.ofMinutes(2)).build()
                    .newCall(request).execute().use { response ->
                        response.isSuccessful &&
                            write(name, mime ?: response.header("Content-Type"), response.body.byteStream())
                    }
            } catch (_: IOException) {
                false
            } catch (_: IllegalArgumentException) {
                false
            }
            toast(if (saved) R.string.download_saved else R.string.download_failed, name)
        }
    }

    fun save(name: String, mime: String, base64: String) {
        work.execute {
            val saved = try {
                write(name, mime, Base64.decode(base64, Base64.DEFAULT).inputStream())
            } catch (_: IllegalArgumentException) {
                false
            }
            toast(if (saved) R.string.download_saved else R.string.download_failed, name)
        }
    }

    /** Into Downloads, hidden until it is whole. */
    private fun write(name: String, mime: String?, input: InputStream): Boolean {
        val resolver = context.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.Downloads.DISPLAY_NAME, name)
            put(MediaStore.Downloads.MIME_TYPE, mime?.substringBefore(';')?.ifEmpty { null } ?: "application/octet-stream")
            put(MediaStore.Downloads.IS_PENDING, 1)
        }
        val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: return false
        return try {
            resolver.openOutputStream(uri)?.use { input.copyTo(it) } ?: throw IOException("no output")
            resolver.update(uri, ContentValues().apply { put(MediaStore.Downloads.IS_PENDING, 0) }, null, null)
            true
        } catch (_: IOException) {
            resolver.delete(uri, null, null)
            false
        }
    }

    private fun toast(text: Int, name: String) = main.post {
        Toast.makeText(context, context.getString(text, name), Toast.LENGTH_SHORT).show()
    }
}
