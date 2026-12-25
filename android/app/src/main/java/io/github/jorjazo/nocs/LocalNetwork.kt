package io.github.jorjazo.nocs

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import okhttp3.OkHttpClient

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
                    synchronized(this@LocalNetwork) {
                        wifi.remove(network)
                        clients.remove(network)
                    }
                    bind()
                }
            },
        )
    }

    /**
     * A client for `url` that goes over Wi-Fi when it is a local box, whatever the
     * process is bound to: the watch, the boxes' checks and the downloads use it
     * (Android's download manager would go over mobile data, outside the process).
     */
    fun client(url: String): OkHttpClient {
        val local = Address.host(url)?.let { Address.isLocal(it) } == true
        val network = synchronized(this) { if (local) wifi.lastOrNull() else null } ?: return Http.client
        synchronized(this) {
            clients[network]?.let { return it }
            val client = Http.client.newBuilder()
                .socketFactory(network.socketFactory)
                .dns { host -> network.getAllByName(host).toList() }
                .build()
            clients[network] = client
            return client
        }
    }

    private val clients = mutableMapOf<Network, OkHttpClient>()

    /** The box the WebView shows now (its address), or null for none. */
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
