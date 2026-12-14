package io.github.jorjazo.nocs

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class NoticesProtocolTest {
    @Test
    fun theStatusSaysWhatRuns() {
        val message = NoticesProtocol.parse("""{"type":"status","boot":"b1","activity":["guiding","plan"]}""")
        assertEquals(NoticesMessage.Status("b1", setOf("guiding", "plan")), message)
    }

    @Test
    fun aNoticeAsTheBoxSendsIt() {
        val text = """{"type":"notice","notice":{"id":3,"time":"2026-12-13T03:00:00+00:00",
            "kind":"group_done","name":"M 42","role":null,"target":"M 42","frame_type":"light",
            "filter":"Ha","exposure":300.0,"count":20,"outcome":null,"dawn":false,"error":null,"free":null}}"""
        val notice = (NoticesProtocol.parse(text) as NoticesMessage.Told).notice
        assertEquals(Notice(3, "group_done", name = "M 42", target = "M 42", frameType = "light", filter = "Ha", exposure = 300.0, count = 20), notice)
        assertFalse(notice.alert)
        assertEquals("notify_group_done", notice.setting)
    }

    @Test
    fun problemsAreAlerts() {
        assertTrue(Notice(1, "guiding_lost").alert)
        assertTrue(Notice(1, "exposure_done", error = "timed out").alert)
        assertTrue(Notice(1, "plan_ended", outcome = "failed").alert)
        assertFalse(Notice(1, "plan_ended", outcome = "completed", dawn = true).alert)
        assertEquals("notify_storage", Notice(1, "storage_error").setting)
    }

    @Test
    fun pingsAndAnythingElse() {
        assertEquals(NoticesMessage.Ping, NoticesProtocol.parse("""{"type":"ping"}"""))
        assertEquals(NoticesMessage.Unknown, NoticesProtocol.parse("""{"type":"later"}"""))
        assertEquals(NoticesMessage.Unknown, NoticesProtocol.parse("not json"))
    }

    @Test
    fun theHelloAsksForWhatWasMissed() {
        val hello = JSONObject(NoticesProtocol.hello("b1", 7))
        assertEquals("hello", hello.getString("type"))
        assertEquals("b1", hello.getString("boot"))
        assertEquals(7, hello.getInt("after"))
        val first = JSONObject(NoticesProtocol.hello(null, null))
        assertTrue(first.isNull("boot") && first.isNull("after"))
    }
}
