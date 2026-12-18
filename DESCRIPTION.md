Immich OpenPaper serves **one photo a day** from an [Immich](https://immich.app) album to a
[paperlesspaper](https://paperlesspaper.de) OpenPaper E Ink frame running the
[offline firmware](https://github.com/paperlesspaper/paperlesspaper-firmware-offline).

The photo is resized, cropped around the faces found by Immich, tone mapped and dithered on the
server, to the exact format of the Spectra 6 panel. The frame only downloads and shows it, then
sleeps until the next change: one wake-up a day, for the longest battery life.

### Features

* **Daily change** at a fixed time (2:00 by default), with tolerance for the frame's clock drift
* **Rotation**: the least shown photos come first, recent and newly added photos are preferred
* **Frame button = next photo**: try the rendering on the panel without waiting for the next day
* **Shared albums**: the photos of every album member take part, with a read-only Immich API key
* **No database**: the counters live in a small JSON file, part of the app backups
* **Pre-rendered buffer**: tomorrow's photo is ready in advance, the frame gets it in milliseconds
* **Colour-accurate**: dithering to the measured colours of the panel, ICC-aware (Display P3 photos)
* **Previews** of what the panel will show, and a status page with the frame's battery and Wi-Fi

Works with the 7.3" (800×480) and 13.3" (1200×1600) frames. Not affiliated with Immich or paperlesspaper.
