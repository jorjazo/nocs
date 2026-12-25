# Troubleshooting

When a problem is not listed here, download the **diagnostics** (System →
Status → Download diagnostics) and attach the zip to a report. It holds the
versions, the state and the last day of logs. It includes your site and your
equipment, so check it before posting it publicly.

## Reaching the box

**The phone or laptop cannot join `NOCS-xxxx`.** It sees the network, or sees it
now and then, but joining never completes. USB 3 devices on the Pi are the usual
cause: they drown out 2.4 GHz Wi-Fi, the only band of the access point (see
[hardware](hardware.md#the-computer)). Unplug the USB devices, USB 3 ones above all,
and join again; plug them back once the phone is on. If the box must stay on the
access point with them plugged in, move USB 3 cables away from the Pi, use shielded
ones, or put the devices that do not need USB 3 on the USB 2 ports.

**`nocs.local` does not open.**
- On the box's own Wi-Fi (`NOCS-xxxx`), open <http://10.42.0.1> instead.
- On another network, some phones do not resolve `.local` names. Find the box's
  address in your router, or plug in a network cable and try again.
- With two boxes on one network, the second one may answer as `nocs-2.local`. Give
  each its own name (System → Network → Change, next to the box's name).

**The box drops off the home Wi-Fi for a minute.** The box noticed that its Wi-Fi had
stopped passing traffic while still connected, and joined the network again. Once in a
while is harmless. If it happens often, the box may be far from the router or the mesh
node, or USB 3 devices may be drowning out its Wi-Fi (see above). A network cable avoids
it altogether.

**The phone keeps leaving the box's Wi-Fi.** The phone prefers networks with
internet. Turn off "switch to mobile data" (Android) or "Wi-Fi assist" (iOS), or
answer "stay connected" when the phone asks. With a USB Wi-Fi adapter, make one
interface the access point and the other the station (System → Network): the access
point then has the home network's internet whenever the station is on it.

**I renamed the box and the app asks me to pair again.** A phone is paired with the
name it used: after a rename, open `http://<new name>.local` and pair it with your
passphrase.

**Tailscale gives no sign-in link.** The box needs the internet to join a tailnet:
join your home Wi-Fi first (System → Network). Once joined, it stays on the tailnet
wherever it has the internet; at a dark site without it, use the box's own Wi-Fi.

**"Pair with Tailscale" does not show up.** Open the box by its tailnet address (the
one System → Network → Tailscale shows, or its `100.x` address), not `nocs.local`, from a device
signed in to the same Tailscale account that put the box on the tailnet. A tagged
box (Tailscale's ACL tags) has no owner: pair with the passphrase.

**HTTPS does not turn on.** The message says what Tailscale answered. The first
certificate needs the internet and takes up to two minutes; Let's Encrypt also limits
how many a name gets in a week. After renaming the box, turn HTTPS on again: the
certificate is for its name.

**There is no Share button, or "From this device".** Browsers allow them only over
HTTPS: turn it on in System → Network → Tailscale and open the box by the `https://` address. Some
browsers cannot share pictures at all.

**I forgot the box's Wi-Fi password.** Reach the box another way (your home Wi-Fi, if
it knows it, or a network cable) and set a new one on System → Network → Access point….
Otherwise, write the image again.

**I forgot the owner passphrase.** Paired phones keep working: nothing needs it until
you pair another device. To reset it you need a shell on the box (an SSH key given
through Raspberry Pi Imager):

```sh
sudo rm /var/lib/nocs/config/auth.json && sudo systemctl restart nocsd
```

The next visit sets a new passphrase; every device has to pair again.

## Warnings in the app

The box's name, at the right of every view's header, says **Nominal**, **Check** or
**Problem**; System → Status says why.

**"The power supply is too weak".** The Pi gets less than 5 V. It may slow down,
lose USB devices or damage its card. Use the official 27 W supply, or a 5 V / 5 A
one; a long or thin cable has the same effect. NOCS also says when it happened last.

**"The CPU runs slower than it can" / "The CPU is hot".** Give the Pi an active
cooler, and shade it during the day.

**"System disk almost full".** Save frames to a USB drive, or download and delete old
nights.

**The clock is wrong, or "Frame times are corrected".** In the field the box takes the
time from your phone when it connects (or from a USB GPS). Without an RTC battery,
the Pi's clock starts wherever it stopped. Open the app once at the start of the night.

## Devices

**A device does not connect.** Profiles shows why on its card. Check the cable and its
power, and that the profile names the right driver. A mount or a power box whose port
is not in the profile is looked for on every serial port when it connects ("Looking
for its port"); "answered on none of … serial ports" means it is unplugged, switched
off, or needs another driver. If you moved it to another USB-serial adapter, choose
**Found when connecting** as its port in the profile, or press **Detect**.

**INDI "Not answering".** NOCS restarts indiserver by itself after about a minute;
you can also restart it on Profiles → Devices and connection → Restart INDI. Every device
reconnects; an exposure in progress is lost.

**A device stops answering** (Error or Offline while the rig is connected). Its
card on Profiles opens a sheet with **Restart driver**, and **Power cycle** when the profile says which
power box output feeds it: the output goes off for 5 seconds, then the driver
restarts. A running sequence does both by itself before retrying (first the driver,
then the power), and lists them in its events. The mount is never power cycled: it
would lose its position.

**Guiding says PHD2 takes the guide camera's video stream.** PHD2's first frame
after connecting did not arrive in time (its alert "exposure error. Trying to use
streaming instead"), and it keeps using the camera's video, which guides worse, until
PHD2 restarts: disconnecting and connecting again does not end it. Tap **Restart PHD2**
on Guiding; a start of guiding restarts it once by itself before calibrating. If it
comes back, look for USB trouble on the guide camera (cable, hub, the bandwidth it
shares with the main sensor on a Duo) in PHD2's debug log (`/var/lib/nocs/Documents/PHD2/`)
and the INDI log.

**A USB drive is "Not mounted".** System → Storage shows why: NOCS reads FAT, exFAT, NTFS, ext4,
btrfs and XFS. An ejected drive is powered off and usually leaves the list: plug it
in again to use or format it. A blank drive, or one in another format (APFS, say),
can be made usable with **Format…** next to it: that erases everything on it and
makes it exFAT, which Windows, macOS and Linux read and write. Do not eject a drive
to format it: **Format…** unmounts it first.

## Updates

Updates need internet: join a network with internet (System → Network → Add a network),
then System → Updates → **Check now**. The list puts NOCS first (a new version or "Up to
date"), then INDI and PHD2, then the rest of the system as a count with how many are
security updates; **All N packages** opens every package with its old and new
version.

NOCS installs them only when you say so, and never while something runs (a
sequence, an exposure, a slew): install by day. Above the button the app says what
installing will do:

- a new NOCS restarts NOCS at the end, and the app reconnects within a minute or so;
- a new INDI or PHD2 is used only after you restart them (Restart INDI, Restart
  PHD2) or the box;
- a new kernel needs a restart of the box. When Ubuntu asks for one, a banner says
  so, with **Restart**.

If the new version of NOCS misbehaves, **Go back** installs the previous one.

## File sharing

**The computer does not see the box under Network.** Windows lists it a minute or so
after File sharing is switched on, and only on the same network: on the box's own
Wi-Fi the computer has to join `NOCS-xxxx`. Type the address instead:
`\\nocs.local\Internal` (Windows) or `smb://nocs.local` (Mac, Linux), with the box's
name if you renamed it. If `.local` does not resolve, use its address
(`\\10.42.0.1\Internal` on its Wi-Fi).

**Windows asks for a user and password, or says it cannot access it.** Windows 11
refuses guest access: log in as user `nocs`, password `nocs` (shown on System → Storage). To let it
in as a guest instead, run in an administrator PowerShell on that computer:

```powershell
Set-SmbClientConfiguration -EnableInsecureGuestLogons $true -RequireSecuritySignature $false
```

**I cannot delete or copy into the folders.** File sharing is read-only, so a computer
cannot change what the app's catalog knows about.

**A USB drive is missing from the shared folders.** Only drives the box mounted itself
are shared, with their `NOCS` folder; an ejected drive leaves the share.
