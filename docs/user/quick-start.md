# Quick start

From a new Raspberry Pi 5 to your first frames, controlled from a phone. No other
computer is needed at the telescope.

## What you need

- A **Raspberry Pi 5** (4 GB or 8 GB) with an active cooler.
- Its **official 27 W power supply**, or a supply that gives 5 V at 5 A. A weak
  supply is the most common cause of trouble: NOCS warns about it.
- A **microSD card** of 32 GB or more, or a **USB SSD** (faster, and it does not wear
  out like a card). NOCS saves frames to a USB drive when one is plugged in, and to
  the card otherwise.
- Optional: the Pi 5's **RTC battery**, so that the clock keeps time while the Pi is
  off, and a **USB GPS** receiver for the time and the site without a phone.
- Your equipment, with its INDI drivers: see [supported hardware](hardware.md).

## 1. Write the image

1. Open [Raspberry Pi Imager](https://www.raspberrypi.com/software/) (2.0 or
   later). Under **App options**, set **Content repository** to **Use custom URL**:
   `https://apt.nocs.app/images/rpi-imager.json`. Imager reloads with NOCS's
   images.
2. Choose **Raspberry Pi 5**, the newest **NOCS**, and your card or SSD. Imager
   downloads the image and checks it. One marked **(testing)**, when listed, is a
   build of the development version, not a release.
3. Optional, under **Customisation**: your home Wi-Fi (the box joins it whenever it
   is in range), a host name, and a user with your public SSH key (public-key
   authentication only). NOCS does not need any of them; without a user there is no
   SSH. The user is an administrator: for `sudo`, give it a password or tick
   passwordless sudo. These settings apply once, at the first boot: later, rename
   the box and change its networks from NOCS.
4. Write. To boot from a USB SSD, write the SSD and take the microSD card out of the
   Pi.

The image is also on the release page, `nocs-<version>-pi5-arm64.img.xz` with its
`.sha256`. Imager writes a file picked with **Use custom** but offers no
customisation for it.

## 2. First boot

Power the Pi on with **its USB devices unplugged**: cameras, USB drives and hubs,
USB 3 ones above all. USB 3 ports and cables drown out 2.4 GHz Wi-Fi, the only band
of the box's own network, and with them plugged in a phone a metre away may see the
network yet never manage to join it. Plug them in once the setup is done (and see
[troubleshooting](troubleshooting.md#reaching-the-box) for the field).

The first boot takes one or two minutes. Without a known network, the Pi then starts
its own Wi-Fi:

| Network | `NOCS-xxxx` (the last four characters of the Pi's serial number) |
|---|---|
| Password | `nocsnocs` (you change it in a moment) |
| Address | <http://nocs.local>, or <http://10.42.0.1> |

Join it from your phone. The phone will warn that this network has no internet:
stay on it. Then open <http://nocs.local> in the browser.

If you gave Imager your home Wi-Fi, join that network instead and open
<http://nocs.local> there.

## 3. Set up

1. **Owner passphrase.** Name this phone and choose a passphrase of at least 8
   characters. It pairs this phone, which then stays signed in. You need the
   passphrase again only to pair another phone or computer.
2. **Set up this box**, in steps; **Back** returns to an earlier one, and nothing
   changes until the last.
   1. **Access point**: your country, and a password of your own for the box's
      Wi-Fi (you may keep `nocsnocs`).
   2. **Home Wi-Fi** (optional): a network the box joins whenever it is in range,
      your home's for example.
   3. **Name**: the box's name, `nocs` until you change it. Phones and computers
      reach it as `http://<name>.local`; give each box a name of its own if you
      have more than one.
   4. **Site** (optional): where the rig stands, by name, latitude, longitude and
      elevation. A rough position is enough: a few kilometres off changes nothing,
      so the nearest town's coordinates from a map will do. **Paste a location**
      takes a Google Maps link or the coordinates Maps copies. Tonight's sky, go to
      and polar alignment need it; you may also leave it for later, in Rig.
   5. **Check and apply**: what the box will do. When you apply, it saves the site
      and makes it the active one, restarts its Wi-Fi with the new password (or
      leaves it for your home network), and the phone drops off it: follow it as
      the screen says, and open `http://<name>.local` again. After a new name the
      box asks for your passphrase once more.
3. Now plug the USB devices in.

## 4. Your equipment

On **Rig**:

1. **New profile**: pick the driver of each device (main camera, guide camera,
   mount, focuser, filter wheel, power box): type its model or maker in the driver
   field, e.g. `AM5`, and tap it in the list under the field. Leave the serial port
   of the mount and the power box as it is: NOCS finds it when it connects and keeps
   it (**Detect** finds it right away). Then the optics (focal length, aperture,
   reducer). Once saved it is the selected profile, unless another one is connected.
2. **Site**, unless you set it up in the first run: add the place where the rig
   stands (latitude, longitude, elevation) and make it the active one. It belongs
   to the box, not to the profile, and the mount gets it when it connects.
   Tonight's sky and polar alignment need it, but only roughly: a few kilometres
   off changes nothing. **From the mount** fills it in from the site the connected
   mount already has (one set with its hand controller or its own app, say), and
   **From the GPS** from a USB GPS's fix, and **From this device**, if you opened the
   app over HTTPS (step 5), from the phone next to the mount; you can still edit the values before
   saving. Or paste a location: a Google Maps link (one shared from the phone too,
   if the box has the internet; for a place by its name, drop a pin and share
   that), or coordinates in decimal degrees or degrees, minutes and seconds
   (`33°26'14"S 70°39'02"W`). The latitude and longitude fields take either form.
3. **Connect**. Every device should end up ready; a device that fails says why, and
   the others carry on. A parked mount is unparked, and some mounts start tracking then.

The phone gives its time to the box and the mount every time it connects, so the
clock is right in the field even without network or RTC battery.

## 5. The night

**Tonight** gets the rig ready with its checklist: connect (the selected
profile, right there), focus, polar alignment. The next step, with the big button, is
the first one not done that can run; a step that cannot run yet says what is missing
(the site, the plate solver, a device that is not ready, a parked mount) and links to
where to fix it, and the checklist moves on to the next step that can. Once all is
done the checklist goes to the bottom, and Tonight shows the night: the darkness
left, where the mount points, the weather (and the forecast, if the profile asks for
one: the box fetches it whenever it has internet, so fetch it at home), the dew
heaters and the camera's cooler, the site and the clocks, and the box itself. Each
card opens and closes, and says how it stands when closed. Every time is the site's
local time. **Explore**
shows the latest image edge to edge, with its histogram and status, and the guiding,
focuser and go to tools over it; take frames or loop, stack a few, and **Save** what
is on screen (or **Download** its picture): nothing is saved until you do. A large
sensor can be read as a smaller one: the **Crop** tile picks APS-C, 4/3, 1″ and other
formats, centred, for every frame from then on (sequences, flats and darks too).
**Sequences** takes the night's frames of what Explore left framed: groups of lights
through each filter, then darks, bias and flats if you want them (**Configure** them,
or **Add missing calibration**). It flips at the meridian, focuses and guides as you
set, keeps each group's stack (lights) or master (darks, bias, flats), and stops to ask
you to cover the telescope or put the flat panel on when the kind of frames changes.
A group of lights can wait between its frames (**Delay between frames**) and can be a
**Timelapse**: the frames are saved without stacking, solving or centring, and at the end
NOCS makes a video of them in the background, which you download from Sequences or watch
from **Session**. Leave the mount tracking to follow an object, or still to see the sky turn.
**Plan** is for nights you know what you want: add your targets (from the catalog,
by coordinates, or from one of your frames), give each its lines of lights, and order
them by priority. Started, it takes the first target that is up with frames left,
switches to one that comes first between frames, and goes on the next night where it
left off; stopped by you it leaves the rig as it is, and when it ends by itself (dawn,
or every target done) it parks and warms the camera. Plan's other side, **By hand**, is
for [nights with people](public-nights.md): a list you go through with a tap each.
While either runs, Explore waits; **Session** keeps the night's frames.
**Visitors** is the night's image for the people around you: switch on **Let others
watch** (Rig → Access) and anyone on the box's network who opens `nocs.local` sees
only that, the stack or the last capture with what it is and how it was taken, and can
download a full-size JPEG of it to share. While you film the Moon, the Sun or a
planet in **Video**, they watch the live video instead. The box runs the
night by itself: you can lock the phone, or close the browser, and come back to it
later.

Frames go to `NOCS/<night>/<type>/<target>/<filter>/` on the USB drive (or the card),
and you can download them from the app. At home, a computer can also open them as a
network folder: switch on **File sharing** on Rig → Storage, then open `\\nocs.local\Internal`
in Windows' File Explorer or `smb://nocs.local` on a Mac (Finder → Go → Connect to
Server) or on Linux. It is read-only and needs no password, so anyone on that network
can read the frames while it is on; Windows 11 asks for a login: user `nocs`, password
`nocs`.

**From anywhere, with Tailscale.** With the box on your home Wi-Fi (it needs the
internet for this), open Rig → Tailscale → **Join a tailnet**, open the link it shows
and sign in to your Tailscale account. From then on, your phone or laptop with
Tailscale reaches the box at the address Rig shows (`http://nocs.<your tailnet>.ts.net`)
wherever both are online, and pairs with **Pair with Tailscale**, without the
passphrase. Other people on your tailnet still need the passphrase.

**HTTPS.** On Rig → Tailscale, **Turn HTTPS on** gives the box a certificate and the
address `https://nocs.<your tailnet>.ts.net`. Opened that way, the app can also share
pictures, keep the phone's screen on (Rig → This screen), copy addresses with a tap and
take the phone's position for a new site. Your tailnet must allow it: in
[Tailscale's admin console](https://login.tailscale.com/admin/dns), enable MagicDNS and
HTTPS Certificates. The box's name and your tailnet's are then published for good in the
public logs of web certificates, so choose the box's name first. Only your tailnet can
open the box, as before, and it needs the internet: at a site without it, keep using the
box's Wi-Fi and `http://nocs.local`.

## 6. At the end

- **Eject** the USB drive on Rig, under Storage, before unplugging it.
- **Shut down** on Rig, under The box → Status, and wait half a minute before you cut
  the power. Cutting it while the box writes can damage the card or the drive.

When something does not work, see [troubleshooting](troubleshooting.md).
