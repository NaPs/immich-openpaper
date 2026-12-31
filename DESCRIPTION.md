Immich OpenPaper serves photos from an [Immich](https://immich.app) album to a
[paperlesspaper](https://paperlesspaper.de) OpenPaper E Ink frame running the
[offline firmware](https://github.com/paperlesspaper/paperlesspaper-firmware-offline):
**a new photo at every pull** by default, or **once a day at a set time** (`CHANGE_TIME`, the behaviour
up to 0.4.x, with the `X-OpenPaper-Sleep-Seconds` header).

The photo is resized, cropped around the faces found by Immich, tone mapped and dithered on the
server, to the exact format of the Spectra 6 panel. The frame only downloads and shows it, then
sleeps until its next pull: the wake-up interval configured on the frame is the only timer.

### Features

* **New photo at every pull**: the frame always gets a different photo (default)
* **Daily change**: `CHANGE_TIME=HH:MM` brings back one photo a day at that time
* **Favorites**: `IMMICH_ALBUM=FAVORITES` serves only photos marked as favorite in Immich
* **Rotation**: the least shown photos come first, recent and newly added photos are preferred
* **Frame button = next photo**: pull on demand to try the rendering on the panel
* **Shared albums**: the photos of every album member take part, with a read-only Immich API key
* **No database**: the counters live in a small JSON file, part of the app backups
* **Pre-rendered buffer**: the next photo is ready in advance, every pull is served in milliseconds
* **Colour-accurate**: dithering to the measured colours of the panel, ICC-aware (Display P3 photos)
* **Previews** of what the panel will show, and a status page with the frame's battery and Wi-Fi

Works with the 7.3" (800×480) and 13.3" (1200×1600) frames. Not affiliated with Immich or paperlesspaper.
