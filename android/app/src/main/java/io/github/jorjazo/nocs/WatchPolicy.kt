package io.github.jorjazo.nocs

/**
 * When the watch tells that the box went out of reach, and when it stops by itself.
 *
 * In view, the app never stops watching. In the background it watches while something
 * runs on the box (a sequence, the plan, guiding, an exposure), and [IDLE_STOP] ms
 * longer to hear how it ended; it gives up on a box out of reach after
 * [UNREACHABLE_STOP] ms. A box out of reach for [CONTACT_LOST] ms while something ran
 * is told once, and so is the contact coming back.
 */
class WatchPolicy {
    companion object {
        const val CONTACT_LOST = 60_000L
        const val IDLE_STOP = 120_000L
        const val UNREACHABLE_STOP = 30 * 60_000L
    }

    enum class Decision { NOTHING, TELL_CONTACT_LOST, STOP }

    var visible = true
        private set
    var activity: Set<String> = emptySet()
        private set
    var connected = false
        private set
    private var contactAt: Long? = null
    private var since = 0L
    private var idleSince: Long? = null
    private var lostTold = false

    fun start(now: Long) {
        since = now
        visible = true
    }

    fun visible(visible: Boolean, now: Long) {
        this.visible = visible
        if (!visible) since = now
    }

    /** A message arrived; returns whether a lost contact was told and is now back. */
    fun contact(now: Long): Boolean {
        connected = true
        contactAt = now
        val back = lostTold
        lostTold = false
        return back
    }

    fun disconnected() {
        connected = false
    }

    fun activity(activity: Set<String>, now: Long) {
        this.activity = activity
        idleSince = if (activity.isEmpty()) idleSince ?: now else null
    }

    fun decide(now: Long): Decision {
        if (visible) return Decision.NOTHING
        val lastContact = contactAt
        if (!connected) {
            if (now - maxOf(lastContact ?: 0L, since) >= UNREACHABLE_STOP) return Decision.STOP
            if (lastContact != null && activity.isNotEmpty() && !lostTold &&
                now - lastContact >= CONTACT_LOST
            ) {
                lostTold = true
                return Decision.TELL_CONTACT_LOST
            }
            return Decision.NOTHING
        }
        val idle = idleSince
        if (activity.isEmpty() && idle != null && now - maxOf(idle, since) >= IDLE_STOP) {
            return Decision.STOP
        }
        return Decision.NOTHING
    }
}
