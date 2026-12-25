package io.github.jorjazo.nocs

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AddressTest {
    @Test
    fun whatSomeoneTypesBecomesAnAddress() {
        assertEquals("http://nocs.local", Address.normalize("nocs.local"))
        assertEquals("http://nocs.local", Address.normalize(" http://NOCS.local/ "))
        assertEquals("http://10.42.0.1:8000", Address.normalize("10.42.0.1:8000"))
        assertEquals("https://nocs.tail1234.ts.net", Address.normalize("https://nocs.tail1234.ts.net"))
        assertNull(Address.normalize(""))
        assertNull(Address.normalize("ftp://nocs.local"))
        assertNull(Address.normalize("nocs local"))
        assertNull(Address.normalize("http://nocs.local/some/page"))
    }

    @Test
    fun aBoxFoundOnThePortItAnnounces() {
        assertEquals("http://nocs.local", Address.of("nocs.local", 80))
        assertEquals("http://192.168.1.20:8000", Address.of("192.168.1.20", 8000))
        assertEquals("http://[fe80::1]", Address.of("fe80::1", 80))
    }

    @Test
    fun theBoxsOwnPagesStayInTheApp() {
        assertTrue(Address.sameOrigin("http://nocs.local/#/rig", "http://nocs.local"))
        assertTrue(Address.sameOrigin("http://nocs.local:80/api/x", "http://nocs.local"))
        assertFalse(Address.sameOrigin("https://nocs.local/", "http://nocs.local"))
        assertFalse(Address.sameOrigin("https://maps.example.org/", "http://nocs.local"))
    }

    @Test
    fun anAddressesOrigin() {
        assertEquals("https://nocs.tail1234.ts.net", Address.origin("https://nocs.tail1234.ts.net/#/rig"))
        assertEquals("http://10.42.0.1:8000", Address.origin("http://10.42.0.1:8000/api/x?y=1"))
        assertNull(Address.origin("mailto:someone"))
    }

    @Test
    fun theNoticesWebSocket() {
        assertEquals("ws://nocs.local/api/notices", Address.websocket("http://nocs.local", "/api/notices"))
        assertEquals("wss://box.ts.net/api/notices", Address.websocket("https://box.ts.net", "/api/notices"))
    }

    @Test
    fun localAddressesAreReachedOverWifi() {
        listOf("nocs.local", "nocs", "10.42.0.1", "192.168.1.20", "172.20.0.5", "169.254.3.4", "fe80::1", "fd12::3")
            .forEach { assertTrue(it, Address.isLocal(it)) }
        listOf("nocs.tail1234.ts.net", "8.8.8.8", "172.32.0.1", "100.101.102.103")
            .forEach { assertFalse(it, Address.isLocal(it)) }
    }
}
