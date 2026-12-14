package io.github.jorjazo.nocs

import io.github.jorjazo.nocs.WatchPolicy.Decision
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WatchPolicyTest {
    private val policy = WatchPolicy().apply { start(0) }

    @Test
    fun inViewItNeverStops() {
        policy.contact(0)
        policy.activity(emptySet(), 0)
        assertEquals(Decision.NOTHING, policy.decide(WatchPolicy.UNREACHABLE_STOP * 2))
    }

    @Test
    fun inTheBackgroundItWatchesWhileSomethingRuns() {
        policy.contact(0)
        policy.activity(setOf("sequence"), 0)
        policy.visible(false, 0)
        assertEquals(Decision.NOTHING, policy.decide(10 * WatchPolicy.IDLE_STOP))
        policy.activity(emptySet(), 1_000)
        assertEquals(Decision.NOTHING, policy.decide(1_000 + WatchPolicy.IDLE_STOP - 1))
        assertEquals(Decision.STOP, policy.decide(1_000 + WatchPolicy.IDLE_STOP))
    }

    @Test
    fun idleInViewForLongItStillHearsHowThingsEndAfterLeaving() {
        policy.contact(0)
        policy.activity(emptySet(), 0)
        policy.visible(false, 3_600_000)
        assertEquals(Decision.NOTHING, policy.decide(3_600_000 + 1_000))
        assertEquals(Decision.STOP, policy.decide(3_600_000 + WatchPolicy.IDLE_STOP))
    }

    @Test
    fun aBoxOutOfReachWhileSomethingRanIsToldOnceAndItsReturnToo() {
        policy.contact(0)
        policy.activity(setOf("guiding"), 0)
        policy.visible(false, 0)
        policy.disconnected()
        assertEquals(Decision.NOTHING, policy.decide(WatchPolicy.CONTACT_LOST - 1))
        assertEquals(Decision.TELL_CONTACT_LOST, policy.decide(WatchPolicy.CONTACT_LOST))
        assertEquals(Decision.NOTHING, policy.decide(WatchPolicy.CONTACT_LOST + 5_000))
        assertTrue(policy.contact(WatchPolicy.CONTACT_LOST + 10_000))
        assertFalse(policy.contact(WatchPolicy.CONTACT_LOST + 20_000))
    }

    @Test
    fun itGivesUpOnABoxOutOfReachForLong() {
        policy.visible(false, 0)
        assertEquals(Decision.NOTHING, policy.decide(WatchPolicy.UNREACHABLE_STOP - 1))
        assertEquals(Decision.STOP, policy.decide(WatchPolicy.UNREACHABLE_STOP))
    }

    @Test
    fun nothingRunningOutOfReachIsNotTold() {
        policy.contact(0)
        policy.activity(emptySet(), 0)
        policy.visible(false, 0)
        policy.disconnected()
        assertEquals(Decision.NOTHING, policy.decide(WatchPolicy.CONTACT_LOST * 2))
    }
}
