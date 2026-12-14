package io.github.jorjazo.nocs

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

class NocsApp : Application() {
    override fun onCreate() {
        super.onCreate()
        LocalNetwork.start(this)
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannels(
            listOf(
                channel(Channels.WATCH, R.string.channel_watch, R.string.channel_watch_description, NotificationManager.IMPORTANCE_LOW),
                channel(Channels.ALERTS, R.string.channel_alerts, R.string.channel_alerts_description, NotificationManager.IMPORTANCE_HIGH),
                channel(Channels.EVENTS, R.string.channel_events, R.string.channel_events_description, NotificationManager.IMPORTANCE_DEFAULT),
            ),
        )
    }

    private fun channel(id: String, name: Int, description: Int, importance: Int) =
        NotificationChannel(id, getString(name), importance).apply {
            this.description = getString(description)
        }
}

object Channels {
    const val WATCH = "watch"
    const val ALERTS = "alerts"
    const val EVENTS = "events"
}

object Http {
    val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()

    fun userAgent(): String = "NOCS-Android/${BuildConfig.VERSION_NAME}"
}
