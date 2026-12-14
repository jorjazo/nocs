package io.github.jorjazo.nocs

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.View
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.edit
import androidx.core.net.toUri
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.isVisible
import com.google.android.material.dialog.MaterialAlertDialogBuilder

/**
 * A box's web app, full screen in a WebView, with what the page cannot do itself:
 * keeping the screen on, downloads, files to upload, and the watch in the background
 * ([WatchService]) while the box is open.
 */
class BoxActivity : AppCompatActivity() {
    companion object {
        private const val EXTRA_URL = "url"
        private const val EXTRA_NAME = "name"

        fun open(context: Context, box: Box) {
            context.startActivity(
                Intent(context, BoxActivity::class.java)
                    .putExtra(EXTRA_URL, box.url)
                    .putExtra(EXTRA_NAME, box.name)
                    .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP),
            )
        }
    }

    private lateinit var web: WebView
    private lateinit var unreachable: View
    private lateinit var box: Box
    private lateinit var downloads: Downloads
    private var chosen: ValueCallback<Array<Uri>>? = null

    private val chooseFiles = registerForActivityResult(ActivityResultContracts.GetMultipleContents()) { uris ->
        chosen?.onReceiveValue(uris.toTypedArray())
        chosen = null
    }

    private val askNotifications = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        askBattery()
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val chosenBox = boxFrom(intent)
        if (chosenBox == null) {
            startActivity(Intent(this, MainActivity::class.java).putExtra(MainActivity.EXTRA_CHOOSE, true))
            finish()
            return
        }
        box = chosenBox
        setContentView(R.layout.activity_box)
        val root = findViewById<View>(R.id.root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime(),
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        web = findViewById(R.id.web)
        unreachable = findViewById(R.id.unreachable)
        downloads = Downloads(this)
        findViewById<View>(R.id.retry).setOnClickListener { load() }
        findViewById<View>(R.id.other_boxes).setOnClickListener { otherBoxes() }

        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            userAgentString = "$userAgentString ${Http.userAgent()}"
        }
        CookieManager.getInstance().setAcceptCookie(true)
        web.addJavascriptInterface(Bridge(), "NocsAndroid")
        web.webViewClient = Client()
        web.webChromeClient = Chrome()
        web.setDownloadListener { url, userAgent, disposition, mime, _ ->
            downloads.start(web, url, userAgent, disposition, mime)
        }
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (web.canGoBack() && !unreachable.isVisible) web.goBack() else otherBoxes()
                }
            },
        )
        if (savedInstanceState == null || web.restoreState(savedInstanceState) == null) load()
        askNotifications()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        val chosenBox = boxFrom(intent) ?: return
        if (chosenBox.url != box.url) {
            box = chosenBox
            load()
            WatchService.watch(this, box)
        }
    }

    override fun onStart() {
        super.onStart()
        LocalNetwork.use(box.url)
        WatchService.watch(this, box)
        WatchService.visible(true)
    }

    override fun onPause() {
        CookieManager.getInstance().flush()
        super.onPause()
    }

    override fun onStop() {
        WatchService.visible(false)
        super.onStop()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }

    override fun onDestroy() {
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }

    private fun boxFrom(intent: Intent): Box? {
        val url = intent.getStringExtra(EXTRA_URL)
        val name = intent.getStringExtra(EXTRA_NAME)
        return if (url != null && name != null) Box(url, name) else BoxStore(this).last
    }

    private fun load() {
        unreachable.isVisible = false
        LocalNetwork.use(box.url)
        web.loadUrl("${box.url}/")
    }

    private fun otherBoxes() {
        startActivity(
            Intent(this, MainActivity::class.java)
                .putExtra(MainActivity.EXTRA_CHOOSE, true)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP),
        )
        finish()
    }

    // -- what watching needs -------------------------------------------------------

    private fun askNotifications() {
        val granted = Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
            PackageManager.PERMISSION_GRANTED
        if (granted) askBattery() else askNotifications.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    /** Once: let the watch run with the phone asleep (Android's battery optimization cuts it). */
    private fun askBattery() {
        val prefs = getSharedPreferences("asked", MODE_PRIVATE)
        if (prefs.getBoolean("battery", false) || batteryAllowed(this)) return
        prefs.edit { putBoolean("battery", true) }
        MaterialAlertDialogBuilder(this)
            .setTitle(R.string.battery_title)
            .setMessage(R.string.battery_body)
            .setPositiveButton(R.string.battery_allow) { _, _ -> allowBattery(this) }
            .setNegativeButton(R.string.battery_later, null)
            .show()
    }

    // -- the page ------------------------------------------------------------------

    /** What the page finds as `window.NocsAndroid` (web/src/lib/android.ts). */
    inner class Bridge {
        @JavascriptInterface
        fun keepScreenOn(on: Boolean) = runOnUiThread {
            if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        @JavascriptInterface
        fun openSettings() = runOnUiThread {
            startActivity(Intent(this@BoxActivity, SettingsActivity::class.java))
        }

        /** A file the page made (a blob: or data: link), as base64. */
        @JavascriptInterface
        fun saveFile(name: String, mime: String, base64: String) = runOnUiThread {
            downloads.save(name, mime, base64)
        }
    }

    private inner class Client : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val url = request.url.toString()
            if (Address.sameOrigin(url, box.url)) return false
            // A box on a tailnet with HTTPS on sends http:// there: it is the same box,
            // whose pairing belongs to its https:// address from now on.
            val origin = Address.origin(url)
            if (origin != null && origin.startsWith("https://") && box.url.startsWith("http://") &&
                Address.host(origin) == Address.host(box.url)
            ) {
                box = box.copy(url = origin)
                BoxStore(this@BoxActivity).remember(box)
                LocalNetwork.use(box.url)
                WatchService.watch(this@BoxActivity, box)
                return false
            }
            // Anything else (Tailscale's address, a site's map, the docs) opens outside.
            try {
                startActivity(Intent(Intent.ACTION_VIEW, request.url))
            } catch (_: ActivityNotFoundException) {
                Toast.makeText(this@BoxActivity, R.string.no_app_for_link, Toast.LENGTH_SHORT).show()
            }
            return true
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (!request.isForMainFrame) return
            findViewById<TextView>(R.id.unreachable_title).text = getString(R.string.box_unreachable, box.name)
            unreachable.isVisible = true
        }
    }

    private inner class Chrome : WebChromeClient() {
        override fun onShowFileChooser(
            webView: WebView,
            callback: ValueCallback<Array<Uri>>,
            params: FileChooserParams,
        ): Boolean {
            chosen?.onReceiveValue(null)
            chosen = callback
            val type = params.acceptTypes.firstOrNull { it.isNotBlank() }?.takeIf { it.contains('/') } ?: "*/*"
            return try {
                chooseFiles.launch(type)
                true
            } catch (_: ActivityNotFoundException) {
                chosen = null
                false
            }
        }
    }
}

fun batteryAllowed(context: Context): Boolean =
    context.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(context.packageName)

@SuppressLint("BatteryLife") // the watch is the app's reason to be: it says why first
fun allowBattery(context: Context) {
    val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, "package:${context.packageName}".toUri())
    try {
        context.startActivity(intent)
    } catch (_: ActivityNotFoundException) {
        context.startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
    }
}
