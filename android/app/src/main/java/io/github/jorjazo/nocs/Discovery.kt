package io.github.jorjazo.nocs

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import android.os.Handler
import android.os.Looper
import java.net.Inet4Address
import java.net.InetAddress
import java.net.UnknownHostException
import java.util.concurrent.Executors

/**
 * Finds the boxes on the network: each announces `_nocs._tcp` under its hostname
 * (packaging/appliance: avahi's nocs.service). A box found is asked for its health;
 * its address is its mDNS name when the phone resolves it (pairings belong to the
 * name a box is opened by, and its IP address may change), else its IP address.
 */
class Discovery(context: Context, private val onChange: (List<Box>) -> Unit) {
    private val nsd = context.getSystemService(NsdManager::class.java)
    private val main = Handler(Looper.getMainLooper())
    private val checks = Executors.newSingleThreadExecutor()
    private val found = linkedMapOf<String, Box>()
    private val queue = ArrayDeque<NsdServiceInfo>()
    private var resolving = false
    private var listener: NsdManager.DiscoveryListener? = null

    fun start() {
        if (listener != null) return
        val discovery = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(serviceType: String) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                main.post { listener = null }
            }
            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
            override fun onServiceFound(info: NsdServiceInfo) {
                main.post { queue.addLast(info); resolveNext() }
            }
            override fun onServiceLost(info: NsdServiceInfo) {
                main.post { if (found.remove(info.serviceName) != null) changed() }
            }
        }
        listener = discovery
        nsd.discoverServices(TYPE, NsdManager.PROTOCOL_DNS_SD, discovery)
    }

    fun stop() {
        listener?.let { runCatching { nsd.stopServiceDiscovery(it) } }
        listener = null
        queue.clear()
        found.clear()
    }

    private fun resolveNext() {
        if (resolving || listener == null) return
        val info = queue.removeFirstOrNull() ?: return
        resolving = true
        @Suppress("DEPRECATION") // its replacement needs Android 14
        nsd.resolveService(
            info,
            object : NsdManager.ResolveListener {
                override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) {
                    main.post { resolving = false; resolveNext() }
                }

                override fun onServiceResolved(info: NsdServiceInfo) {
                    val address = address(info)
                    main.post { resolving = false; resolveNext() }
                    if (address != null) checks.execute { check(info.serviceName, address, info.port) }
                }
            },
        )
    }

    private fun check(name: String, address: InetAddress, port: Int) {
        val byName = "${name.lowercase()}.local"
        val url = if (resolves(byName)) Address.of(byName, port) else Address.of(address.hostAddress ?: return, port)
        val health = Health.fetch(url) ?: return
        main.post {
            if (listener == null) return@post
            found[name] = Box(url, health.name)
            changed()
        }
    }

    private fun changed() = onChange(found.values.toList())

    private companion object {
        const val TYPE = "_nocs._tcp."

        fun address(info: NsdServiceInfo): InetAddress? = if (Build.VERSION.SDK_INT >= 34) {
            info.hostAddresses.firstOrNull { it is Inet4Address } ?: info.hostAddresses.firstOrNull()
        } else {
            @Suppress("DEPRECATION")
            info.host
        }

        fun resolves(name: String): Boolean = try {
            InetAddress.getByName(name) != null
        } catch (_: UnknownHostException) {
            false
        } catch (_: SecurityException) {
            false
        }
    }
}
