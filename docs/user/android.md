# The Android app

NOCS works in any browser, and on Android it also comes as an app. The app shows
the same pages as the browser, and adds a few things a page cannot do:

- It **finds the boxes** on the network by itself: no need to type `nocs.local`.
- It **keeps the screen on** while it is in view (Rig → Settings → This screen).
- It **tells you with the phone locked** when:
  - guiding loses the star for half a minute;
  - a device of the connected profile goes away (an error, disconnected, no answer);
  - the disk is almost full, or frames cannot be saved;
  - an exposure (or a series) of Explore's ends;
  - a group of a sequence or the plan takes its last frame;
  - a sequence or the plan completes, fails, or ends at dawn (not when you stop it);
  - dawn comes at the box's site;
  - the box stops answering for a minute while something runs on it, and when it
    answers again.

It needs Android 10 or later. There is no app for iPhones yet: use the browser.

## Installing it

The box carries the app. In the browser, on the phone, open the box (`http://nocs.local`)
and go to **Rig → Settings → Android app → Download the app (APK)**. Open the
downloaded file; Android asks first to allow installing apps from the browser.

It is also attached to each [release on GitHub](https://github.com/jorjazo/nocs/releases),
as `nocs-android-<version>.apk`.

## The first time

1. Join the box's Wi-Fi (`NOCS-…`), or the network the box joined.
2. Open NOCS. The box appears under **On this network**; tap it. A box on a PC, or
   reached through Tailscale, is added with **Add by address** (`192.168.1.20:8000`,
   `nocs.tail1234.ts.net`).
3. Pair the app with the owner passphrase, as in a browser. The app is a device of
   its own in Rig → Access ("NOCS on Android").
4. Allow notifications, and let NOCS run in the background: without it, Android may
   cut the connection to save battery once the phone sleeps, and the notices stop.

From then on the app opens straight on that box. Back leads to the list of boxes.

## While it watches

While a box is open in the app, and in the background while something runs on it
(a sequence, the plan, guiding, an exposure), a quiet notification says **Watching
<box>** and what runs. Two minutes after everything stopped, it stops watching by
itself; **Stop watching** in that notification stops it at once. Opening the app
again starts it again.

The phone has to stay on the box's network (its Wi-Fi, or the network it joined):
the notices come from the box itself, not through the internet. On the box's own
Wi-Fi, which has no internet, the app talks to the box over Wi-Fi even while
Android keeps mobile data for the rest.

Which notices it shows: **Rig → Settings → Android app → App settings** (or the ⋮
menu on the list of boxes). Android's own settings for the app can also silence
"The night" (the night's events) and keep "Problems".
