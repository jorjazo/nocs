package io.github.jorjazo.nocs

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import android.webkit.CookieManager
import androidx.core.app.NotificationCompat
import androidx.core.content.edit
import androidx.preference.PreferenceManager
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener

/**
 * Watches the box the app shows over its notices WebSocket (`/api/notices`), with the
 * phone locked too: each notice becomes a notification, as the settings allow.
 *
 * It runs as a foreground service (Android's price for a connection that lasts the
 * night), started when a box opens in the app. In the background it stops by itself
 * when nothing runs on the box ([WatchPolicy]), or from its notification.
 */
class WatchService : Service() {
    companion object {
        private const val ACTION_WATCH = "io.github.jorjazo.nocs.action.WATCH"
        private const val ACTION_STOP = "io.github.jorjazo.nocs.action.STOP"
        private const val EXTRA_URL = "url"
        private const val EXTRA_NAME = "name"
        private const val ONGOING = 1
        private const val CONTACT = 2
        private const val NOTICES = 100
        private const val TICK = 5_000L
        // A connection silent this long is dead: the box pings every 20 s.
        private const val SILENCE = 50_000L
        private const val REVOKED = 4401

        @SuppressLint("StaticFieldLeak") // the service itself, cleared in onDestroy
        @Volatile
        private var running: WatchService? = null

        /** Watch `box` (from an activity in view: Android refuses it from the background). */
        fun watch(context: Context, box: Box) {
            val intent = Intent(context, WatchService::class.java)
                .setAction(ACTION_WATCH)
                .putExtra(EXTRA_URL, box.url)
                .putExtra(EXTRA_NAME, box.name)
            context.startForegroundService(intent)
        }

        /** The app went out of view, or came back. */
        fun visible(visible: Boolean) {
            running?.let { it.main.post { it.onVisible(visible) } }
        }
    }

    private val main = Handler(Looper.getMainLooper())
    private val policy = WatchPolicy()
    private var box: Box? = null
    private var socket: WebSocket? = null
    private var generation = 0
    private var boot: String? = null
    private var lastId: Int? = null
    private var heardAt = 0L
    private var retry = 0
    private var unpaired = false
    // The pairing's cookie the last connection sent.
    private var cookie: String? = null
    // Stopping: what the connection says as it closes is not shown any more.
    private var finished = false
    private val notifications by lazy { getSystemService(NotificationManager::class.java) }
    private val ticker = object : Runnable {
        override fun run() {
            tick()
            main.postDelayed(this, TICK)
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        running = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            finish()
            return START_NOT_STICKY
        }
        val url = intent?.getStringExtra(EXTRA_URL)
        val name = intent?.getStringExtra(EXTRA_NAME)
        if (intent?.action != ACTION_WATCH || url == null || name == null) {
            // Restarted by Android without a box to watch.
            startForeground(ONGOING, ongoing(), ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
            finish()
            return START_NOT_STICKY
        }
        val now = SystemClock.elapsedRealtime()
        finished = false
        policy.start(now)
        startForeground(ONGOING, ongoing(), ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        if (box?.url != url) {
            box = Box(url, name)
            restoreProgress(url)
            reconnect(0)
        } else if (socket == null || unpaired) {
            // Back in view, perhaps paired now: try at once.
            reconnect(0)
        }
        main.removeCallbacks(ticker)
        main.postDelayed(ticker, TICK)
        refresh()
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        running = null
        main.removeCallbacksAndMessages(null)
        socket?.cancel()
        socket = null
        super.onDestroy()
    }

    private fun onVisible(visible: Boolean) {
        policy.visible(visible, SystemClock.elapsedRealtime())
        refresh()
        tick()
    }

    private fun finish() {
        finished = true
        generation += 1
        main.removeCallbacksAndMessages(null)
        socket?.close(1000, null)
        socket = null
        policy.disconnected()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    // -- the connection ------------------------------------------------------------

    private fun reconnect(delay: Long) {
        generation += 1
        socket?.cancel()
        socket = null
        policy.disconnected()
        val turn = generation
        main.postDelayed({ if (turn == generation) connect() }, delay)
    }

    private fun connect() {
        val box = box ?: return
        val turn = generation
        cookie = CookieManager.getInstance().getCookie(box.url)
        val request = Request.Builder()
            .url(Address.websocket(box.url, "/api/notices"))
            .header("User-Agent", Http.userAgent())
            .apply { cookie?.let { header("Cookie", it) } }
            .build()
        heardAt = SystemClock.elapsedRealtime()
        socket = LocalNetwork.client(box.url).newWebSocket(
            request,
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    main.post {
                        if (turn != generation) return@post
                        webSocket.send(NoticesProtocol.hello(boot, lastId))
                    }
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    main.post { if (turn == generation) heard(NoticesProtocol.parse(text)) }
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    main.post { if (turn == generation) lost(code == REVOKED) }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    val refused = response?.code == 403 || response?.code == 401
                    main.post { if (turn == generation) lost(refused) }
                }
            },
        )
    }

    private fun lost(refused: Boolean) {
        if (finished) return
        unpaired = refused
        retry += 1
        // Quickly at first (the box restarting), then every half minute; a phone not
        // paired is not going to be paired by trying: once a minute.
        val delay = if (refused) 60_000L else minOf(30_000L, 1_000L shl minOf(retry, 5))
        reconnect(delay)
        refresh()
    }

    private fun heard(message: NoticesMessage) {
        val now = SystemClock.elapsedRealtime()
        heardAt = now
        retry = 0
        unpaired = false
        if (policy.contact(now)) contactBack()
        when (message) {
            is NoticesMessage.Status -> {
                if (message.boot != boot) {
                    // nocsd restarted: its notices count from 1 again.
                    boot = message.boot
                    lastId = null
                    saveProgress()
                }
                policy.activity(message.activity, now)
                refresh()
            }
            is NoticesMessage.Told -> {
                val id = message.notice.id
                if (lastId == null || id > lastId!!) {
                    lastId = id
                    saveProgress()
                    show(message.notice)
                }
            }
            NoticesMessage.Ping, NoticesMessage.Unknown -> {}
        }
    }

    private fun tick() {
        val now = SystemClock.elapsedRealtime()
        if (socket != null && policy.connected && now - heardAt > SILENCE) lost(false)
        // Paired in the page meanwhile: no need to wait for the next try. The WebView
        // writes a new cookie to disk only every half minute or so: now, so that the
        // pairing outlives the app being killed (an update, a phone short of memory).
        val url = box?.url
        if (unpaired && url != null && CookieManager.getInstance().getCookie(url) != cookie) {
            CookieManager.getInstance().flush()
            reconnect(0)
        }
        when (policy.decide(now)) {
            WatchPolicy.Decision.STOP -> finish()
            WatchPolicy.Decision.TELL_CONTACT_LOST -> contactLost()
            WatchPolicy.Decision.NOTHING -> {}
        }
    }

    // -- what it remembers (the notices already told) ------------------------------

    private fun restoreProgress(url: String) {
        val prefs = getSharedPreferences("watch", MODE_PRIVATE)
        if (prefs.getString("url", null) == url) {
            boot = prefs.getString("boot", null)
            lastId = prefs.getInt("last", -1).takeIf { it >= 0 }
        } else {
            boot = null
            lastId = null
        }
    }

    private fun saveProgress() {
        getSharedPreferences("watch", MODE_PRIVATE).edit {
            putString("url", box?.url)
            putString("boot", boot)
            putInt("last", lastId ?: -1)
        }
    }

    // -- notifications -------------------------------------------------------------

    private fun open(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        Intent(this, BoxActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun ongoing(): Notification {
        val name = box?.name ?: getString(R.string.app_name)
        val text = when {
            unpaired -> getString(R.string.watch_unpaired)
            !policy.connected -> getString(R.string.watch_connecting)
            policy.activity.isEmpty() -> getString(R.string.watch_idle)
            else -> getString(R.string.watch_running, NoticeText.activity(this, policy.activity))
        }
        val stop = PendingIntent.getService(
            this,
            1,
            Intent(this, WatchService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, Channels.WATCH)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(getString(R.string.watch_title, name))
            .setContentText(text)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(open())
            .addAction(0, getString(R.string.watch_stop), stop)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun refresh() {
        if (box != null && !finished) notifications.notify(ONGOING, ongoing())
    }

    private fun enabled(setting: String): Boolean =
        PreferenceManager.getDefaultSharedPreferences(this).getBoolean(setting, true)

    private fun show(notice: Notice) {
        if (!enabled(notice.setting)) return
        val shown = NoticeText.of(this, notice)
        val notification = NotificationCompat.Builder(this, if (notice.alert) Channels.ALERTS else Channels.EVENTS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(shown.title)
            .setContentText(shown.text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(shown.text))
            .setSubText(box?.name)
            .setCategory(if (notice.alert) NotificationCompat.CATEGORY_ERROR else NotificationCompat.CATEGORY_STATUS)
            .setPriority(if (notice.alert) NotificationCompat.PRIORITY_HIGH else NotificationCompat.PRIORITY_DEFAULT)
            .setAutoCancel(true)
            .setContentIntent(open())
            .build()
        // One notification per kind: the latest group done replaces the one before.
        notifications.notify(NOTICES + kinds.indexOf(notice.kind).coerceAtLeast(0), notification)
    }

    private val kinds = listOf(
        "exposure_done", "group_done", "sequence_ended", "plan_ended", "guiding_lost",
        "device_lost", "storage_low", "storage_error", "dawn",
    )

    private fun contactLost() {
        if (!enabled("notify_contact")) return
        val name = box?.name ?: return
        val notification = NotificationCompat.Builder(this, Channels.ALERTS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(getString(R.string.notice_contact_lost, name))
            .setContentText(getString(R.string.notice_contact_lost_body))
            .setStyle(NotificationCompat.BigTextStyle().bigText(getString(R.string.notice_contact_lost_body)))
            .setCategory(NotificationCompat.CATEGORY_ERROR)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(open())
            .build()
        notifications.notify(CONTACT, notification)
    }

    private fun contactBack() {
        if (!enabled("notify_contact")) return
        val name = box?.name ?: return
        val notification = NotificationCompat.Builder(this, Channels.EVENTS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(getString(R.string.notice_contact_back, name))
            .setAutoCancel(true)
            .setTimeoutAfter(10 * 60_000L)
            .setContentIntent(open())
            .build()
        notifications.notify(CONTACT, notification)
    }
}
