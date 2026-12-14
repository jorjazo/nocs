package io.github.jorjazo.nocs

import android.app.DownloadManager
import android.content.ContentValues
import android.content.Context
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.WebView
import android.widget.Toast
import androidx.core.net.toUri
import java.io.IOException
import org.json.JSONObject

/**
 * The page's downloads (frames, a session's report, a recording, the diagnostics), into
 * the phone's Downloads: the box's files by Android's download manager, with the
 * pairing's cookie; files the page made itself (blob: and data: links) through the bridge.
 */
class Downloads(private val context: Context) {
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
        val request = DownloadManager.Request(url.toUri())
            .setTitle(name)
            .setMimeType(mime)
            .addRequestHeader("User-Agent", userAgent)
            .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
            .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
        CookieManager.getInstance().getCookie(url)?.let { request.addRequestHeader("Cookie", it) }
        context.getSystemService(DownloadManager::class.java).enqueue(request)
        Toast.makeText(context, context.getString(R.string.download_started, name), Toast.LENGTH_SHORT).show()
    }

    fun save(name: String, mime: String, base64: String) {
        val resolver = context.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.Downloads.DISPLAY_NAME, name)
            put(MediaStore.Downloads.MIME_TYPE, mime.ifEmpty { "application/octet-stream" })
        }
        val saved = try {
            val bytes = Base64.decode(base64, Base64.DEFAULT)
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw IOException()
            resolver.openOutputStream(uri)?.use { it.write(bytes) } ?: throw IOException()
            true
        } catch (_: IOException) {
            false
        } catch (_: IllegalArgumentException) {
            false
        }
        val text = if (saved) R.string.download_saved else R.string.download_failed
        Toast.makeText(context, context.getString(text, name), Toast.LENGTH_SHORT).show()
    }
}
