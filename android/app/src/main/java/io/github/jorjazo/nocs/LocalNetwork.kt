package io.github.jorjazo.nocs

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest

/**
 * Sends the app's connections to a box on the local network over Wi-Fi.
 *
 * On the box's own access point there is no internet, and Android sends connections
 * over mobile data instead, where the box is not. While the app talks to a local box
 * (`nocs.local`, 10.42.0.1, a home network's address) the whole process, WebView
 * included, is bound to the Wi-Fi network; a box reached otherwise (Tailscale) unbinds it.
 */
object LocalNetwork {
    private lateinit var connectivity: ConnectivityManager
    private val wifi = linkedSetOf<Network>()
    private var host: String? = null

    fun start(context: Context) {
        connectivity = context.getSystemService(ConnectivityManager::class.java)
        val request = NetworkRequest.Builder().addTransportType(NetworkCapabilities.TRANSPORT_WIFI).build()
        connectivity.registerNetworkCallback(
            request,
            object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    synchronized(this@LocalNetwork) { wifi.add(network) }
                    bind()
                }

                override fun onLost(network: Network) {
                    synchronized(this@LocalNetwork) { wifi.remove(network) }
                    bind()
                }
            },
        )
    }

    /** The box the app talks to now (its address), or null for none. */
    fun use(url: String?) {
        synchronized(this) { host = url?.let { Address.host(it) } }
        bind()
    }

    private fun bind() {
        val network = synchronized(this) {
            val h = host
            if (h != null && Address.isLocal(h)) wifi.lastOrNull() else null
        }
        if (connectivity.boundNetworkForProcess != network) connectivity.bindProcessToNetwork(network)
    }
}
