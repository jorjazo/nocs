package io.github.jorjazo.nocs

import java.net.URI
import java.net.URISyntaxException

/** A box's address: `http://host[:port]`, as the app keeps and opens it. */
object Address {
    /** What someone typed (nocs.local, 10.42.0.1:8000, http://…/), or null when it is not an address. */
    fun normalize(input: String): String? {
        var text = input.trim().trimEnd('/')
        if (text.isEmpty() || text.any { it.isWhitespace() }) return null
        if (!text.contains("://")) text = "http://$text"
        val uri = try {
            URI(text)
        } catch (_: URISyntaxException) {
            return null
        }
        val scheme = uri.scheme?.lowercase()
        if (scheme != "http" && scheme != "https") return null
        val host = uri.host?.lowercase() ?: return null
        if (!uri.path.isNullOrEmpty() && uri.path != "/") return null
        val port = if (uri.port != -1) ":${uri.port}" else ""
        return "$scheme://$host$port"
    }

    /** The address of a box found at `host` (a name or an IP address) on `port`. */
    fun of(host: String, port: Int): String {
        val name = if (host.contains(':') && !host.startsWith("[")) "[$host]" else host
        return if (port == 80) "http://$name" else "http://$name:$port"
    }

    /** `scheme://host[:port]` of any address on a box (a page, a redirect's target). */
    fun origin(url: String): String? = try {
        val uri = URI(url)
        val scheme = uri.scheme?.lowercase()
        val host = uri.host?.lowercase()
        if ((scheme != "http" && scheme != "https") || host == null) null
        else "$scheme://$host" + if (uri.port != -1) ":${uri.port}" else ""
    } catch (_: URISyntaxException) {
        null
    }

    fun host(url: String): String? = try {
        URI(url).host?.removePrefix("[")?.removeSuffix("]")
    } catch (_: URISyntaxException) {
        null
    }

    /** Whether `url` is on the same box as `box` (scheme, host and port). */
    fun sameOrigin(url: String, box: String): Boolean = try {
        val a = URI(url)
        val b = URI(box)
        a.scheme.equals(b.scheme, true) && a.host.equals(b.host, true) && port(a) == port(b)
    } catch (_: URISyntaxException) {
        false
    }

    /** A WebSocket's address on the box at `url`. */
    fun websocket(url: String, path: String): String = when {
        url.startsWith("https://") -> "wss://" + url.removePrefix("https://") + path
        else -> "ws://" + url.removePrefix("http://") + path
    }

    /**
     * Whether `host` is on the local network (an mDNS name or a private, link-local
     * or unique-local address): reached over Wi-Fi even when it has no internet.
     */
    fun isLocal(host: String): Boolean {
        val h = host.lowercase().removePrefix("[").removeSuffix("]")
        if (h.endsWith(".local") || !h.contains('.') && !h.contains(':')) return true
        val v4 = h.split('.').mapNotNull { it.toIntOrNull() }
        if (v4.size == 4 && h.count { it == '.' } == 3) {
            val (a, b) = v4
            return a == 10 || a == 192 && b == 168 || a == 172 && b in 16..31 ||
                a == 169 && b == 254 || a == 127
        }
        return h.startsWith("fe80:") || h.startsWith("fc") || h.startsWith("fd")
    }

    private fun port(uri: URI): Int = when {
        uri.port != -1 -> uri.port
        uri.scheme.equals("https", true) -> 443
        else -> 80
    }
}
