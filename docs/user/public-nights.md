# Nights with people

For a night in front of a group, NOCS follows a **list you go through by hand**: you tap
a target when the group is ready, the telescope goes there and centres it, and it stays
until you tap another. NOCS never goes to another target on its own.

A telescope that stacks does move by itself to stay on the target: small corrections, a
new try after something fails, and a **turn to the other side of its mount** when the
target crosses the meridian. That turn is large and comes without warning: keep people
clear of the telescope.

## A list for each night and telescope

Open **Plan → By hand → New list**. Choose the evening, give it a name if you like (the
group's; visitors do not see it) and say what happens at each target:

- **Stack**: the camera stacks without an end, and visitors watch the picture grow on
  their phones.
- **Eyepiece**: the target is centred where the eyepiece looks, and the mount is left
  free, tracking.

Then **Add a target**, as many as you want, in the order you mean to show them. A list
for the eyepiece also takes the Moon and the planets; they cannot be stacked, as they
have no stars to align. Each target says how high it is and until when it is up that
night. **Edit** changes the order, the exposure and the gain, at any time; changing the
exposure or the gain of the target being stacked starts its stack again. A list holds up
to 50 targets.

Every box keeps its own lists. To use one on another telescope, **Export** it (Edit, at
the bottom) and **Import** the file in a list there: a list that stacks leaves the Moon
and the planets out.

Before people arrive, focus, polar align, and try one target: a list never focuses by
itself, which would leave everyone without an image for minutes.

## A telescope that stacks

Tap a target. NOCS goes there, centres it by plate solving and starts a new stack; the
one before is saved. Tap the next one when you want to: there is no number of frames to
wait for. It warns you when the target is about to set.

When something fails (clouds mostly, or a solve, guiding or a device) it says so and
tries again every half a minute, until it works or you tap another target. If the mount
cannot turn at the meridian, after a few tries it leaves that target alone for 15 minutes:
tap another. A full drive, with **Save every frame** on, stops the list and says why.

**Stop** ends it all. The mount goes on tracking, unless it was on its way to a target:
then it stops where it is and may not be tracking. If NOCS says that the mount does not
confirm that it stopped, look at the telescope and tap **Stop** again.

If the box restarts in the middle, it goes on with the same target as soon as the rig is
ready, which can take some minutes; the list says so meanwhile, and Stop keeps it still.
Switched off for more than 15 minutes, it does not go on: the telescope stays still until
you tap.

Only the stacks are kept. Turn **Save every frame** on (Edit) to save the frames too, in
case you want to process them later, before you start the list. **Guiding** needs a guide camera and PHD2; with
exposures of 10 or 20 seconds you can do without.

### What visitors see

Switch on **Let others watch** (Rig → Access). Visitors on the same network open the
box's name, `nocs.local` or the one you gave it (`am5.local`), and need no app and no
passphrase. They see the stack as it grows, what it is, the list with what they have
seen and what comes next, and a button to download the picture. **Last capture** shows the
latest single frame instead, with how long ago it came. While the telescope goes
to the next target the last picture stays, with "Going to …" over it.

The box and the phones have to reach each other:

- Put the box and the visitors on the **same network**. Many routers' *guest* networks
  keep devices apart ("client isolation", "AP isolation"): turn that off, or nobody will
  reach the box. Internet is not needed for it.
- Some phones do not find names that end in `.local`. Give the box a **fixed address**
  in the router and print a QR code with it (`http://192.168.1.50`, say).
- Try it with a phone that is not yours, on that network, before the first group.

## A telescope to look through

This is for a telescope pointed with a camera on a small guide scope, while people look
through the eyepiece. In that telescope's equipment profile, set the **guide scope's
camera as the main camera**, with the guide scope's focal length: it is the camera that
solves and centres.

The guide scope and the telescope never point exactly alike, so teach NOCS the
difference once, at the start of the night:

1. Tap a bright, easy target. NOCS centres it in the camera.
2. Bring it to the middle of the eyepiece, with the arrows on the screen or with the
   mount's own hand controller: it makes no difference.
3. Tap **It is in the eyepiece**. NOCS takes a frame and remembers where the object was
   in it.

From then on it centres every target at that place, tonight and other nights. If the
targets start to land off centre (the tube bends a little as it moves, and a mirror can
shift), bring one to the middle and tap the button again. Do it again too whenever you
take the guide scope off, turn its camera or change the camera's crop. The place belongs to
the equipment profile, and everything NOCS centres with that profile goes there.

After each target the mount is free: correct with the hand controller as you like. That
changes nothing until you tap the button.

The Moon is found by its brightness, and a planet by the stars around it. If a planet is
so bright that the frame does not solve, shorten the solving exposure in the profile.
