# immich-openpaper

Photos from an [Immich](https://immich.app) album on a [paperlesspaper](https://paperlesspaper.de)
OpenPaper E Ink frame running the
[offline firmware](https://github.com/paperlesspaper/paperlesspaper-firmware-offline).
Packaged for [Cloudron](https://www.cloudron.io), also runs with plain Docker.

![Photo and simulated E Ink panel](docs/screenshot.png)

The server picks the photo, crops it around the faces found by Immich, tone maps it and dithers it to the
exact format of the Spectra 6 panel. The frame has nothing to compute: it downloads the image and shows it.

`CHANGE_TIME` selects between two modes:

+ **unset (the default): a new photo at every pull** — whatever the frame sends back, it gets a different
  photo, and the wake-up interval configured on the frame is the only timer (no `X-OpenPaper-Sleep-Seconds`).
+ **`HH:MM`: the daily change of 0.4.x** — a new photo once a day at that time (a slightly early wake-up
  counts too, `EARLY_TOLERANCE_MIN`), and the `X-OpenPaper-Sleep-Seconds` header tells the frame when to
  come back. The frame button shows the next photo.
  

- **Rotation**: the least shown photos come first, new and recent photos are preferred.
- **Favorites**: `IMMICH_ALBUM=FAVORITES` (exact, upper case) — only photos you marked as favorite in
  Immich take part; an album named `favorites` keeps working, an album named `FAVORITES` is picked by its id.
- **Shared albums**: the photos of every member of the album take part; the Immich API key is read-only.
- **No database**: the counters live in a small JSON file, `/app/data/stats.json`, part of the app backups.
- **Pre-rendered buffer**: the next photo is ready in advance; every pull is served in milliseconds.

Works with the 7.3" (800×480) and 13.3" (1200×1600) frames.
Not affiliated with Immich, FUTO or paperlesspaper.

## How the frame and the server talk

Everything relies on what the offline firmware already does (see its README and `src/main.cpp`):

| Firmware behaviour | Use here |
| :--- | :--- |
| Downloads `downloadUrl` at every wake-up (10 s timeout, optional HTTP Basic Auth) | `https://frame.example.com/frame.bmp` |
| A 4-bit BMP of the exact panel size is shown as is, without processing | That is what the server produces (800×480 or 1200×1600) |
| Sends the received `ETag` back in `If-None-Match`; a `304` avoids any refresh of the panel | The ETag holds the asset id and when it was switched to: the frame tells the server what it shows |
| Response header `X-OpenPaper-Sleep-Seconds` (60 to 86400), honoured when present | Sent in daily mode (`CHANGE_TIME`), not sent otherwise: the wake-up interval configured on the frame is the only timer |
| Request header `X-OpenPaper-Wakeup: button` | Press on the button = next photo (a power loss sends `button` too), in daily mode |
| Request header `X-OpenPaper-Display: epd7/epd13` | The server adapts to the panel |
| Battery, Wi-Fi and version headers | Logged, and shown in `/status` |

On an HTTP error, or without an answer within 10 s, the firmware **replaces the photo with an error message**.
The server therefore never keeps the frame waiting more than 6 s: when no image is ready (Immich unavailable…),
it answers `304` (the frame keeps its photo) and the frame comes back at its next pull.

## Requirements

- Immich 3.2 or later (checked against 3.4 and 4.0-rc; older versions use a fallback search).
- A paperlesspaper OpenPaper frame with the offline firmware.
- Cloudron 10, or any Docker host behind an HTTPS reverse proxy.

## Installation

### Cloudron (community app)

In the Cloudron dashboard, add a community app with this URL, or use the CLI:

```bash
cloudron install --location frame \
    --versions-url https://github.com/NaPs/immich-openpaper/blob/main/CloudronVersions.json
```

Updates are offered automatically when a new version is published.

To build from the sources instead (the Cloudron server builds the image itself):

```bash
git clone https://github.com/NaPs/immich-openpaper && cd immich-openpaper
cloudron install --location frame
```

Then configure the app: edit `/app/data/env` with the File manager or the Web terminal of the app and restart
it, or set the variables with the CLI (they take precedence over the file):

```bash
cloudron env set --app frame IMMICH_URL=https://immich.example.com IMMICH_API_KEY=... \
    IMMICH_ALBUM="Photo frame" TIMEZONE=Europe/Paris
```

`/app/data/env` is created at first start, with a generated `FRAME_PASSWORD`. As long as the configuration is
incomplete or invalid, the app still starts and `/frame.bmp` and `/status` answer `503` with the list of problems.

### Docker

```bash
docker run -d --name immich-openpaper -p 8000:8000 -v immich-openpaper:/app/data \
    -e IMMICH_URL=https://immich.example.com -e IMMICH_API_KEY=... -e IMMICH_ALBUM="Photo frame" \
    -e TIMEZONE=Europe/Paris -e PUBLIC_URL=https://frame.example.com \
    ghcr.io/naps/immich-openpaper:latest
```

Put it behind an HTTPS reverse proxy. The frame password is generated in `/app/data/env` at first start
(or set `FRAME_USER` and `FRAME_PASSWORD`). Set `FORWARDED_ALLOW_IPS` to the address of the proxy if needed.

### Immich API key

In Immich: *Account Settings → API Keys*, with an account that can see the album (its owner or a member).
Permissions, all read-only: `album.read`, `asset.read`, `asset.view`, `face.read`.
At start-up, the app checks the permissions of the key and reports the missing ones in the logs and in `/status`.

The photos added by every member of a shared album take part in the rotation: the app never writes to Immich.

### Frame settings

In the Web UI of the offline firmware (*Gerät* tab, over Bluetooth):

- Wi-Fi
- **Download-URL**: `https://frame.example.com/frame.bmp` (up to 128 characters, `https://`)
- **HTTP-Auth Benutzername / Passwort**: `FRAME_USER` / `FRAME_PASSWORD`
- **Aktualisierungs-Intervall**: how often the frame pulls a new photo (e.g. `3600` for one hour). Without
  `CHANGE_TIME` this is the only interval; with `CHANGE_TIME` the server asks the frame to come back at the
  daily change, but the interval still applies between pulls

The **Prüfen** button checks that the frame accepts the image.

## Configuration

| Variable | Default | Role |
| :--- | :--- | :--- |
| `IMMICH_URL` | | Immich URL, e.g. `https://immich.example.com` |
| `IMMICH_API_KEY` | | API key (see above) |
| `IMMICH_ALBUM` | | Album name or id — or `FAVORITES` (exact, upper case) for only photos marked as favorite in Immich |
| `FRAME_USER`, `FRAME_PASSWORD` | | HTTP Basic Auth of the frame (and of `/status`, `/preview`) |
| `TIMEZONE` | `UTC` | Time zone, e.g. `Europe/Paris` (not `TZ`, which the platform may set) |
| `CHANGE_TIME` | *(unset)* | `HH:MM`: daily change (the 0.4.x behaviour, with `X-OpenPaper-Sleep-Seconds`). Unset or invalid: a new photo at every pull |
| `EARLY_TOLERANCE_MIN` | `20` | Daily mode: a wake-up this many minutes early still counts as the new day (ESP32 clock drift) |
| `FRESH_DAYS` | `30` | Maximum age of a prioritised new photo |
| `RECENCY_HALF_LIFE_DAYS` | `60` | Half-life of the recency bonus |
| `RECENCY_FLOOR` | `0.05` | Minimum weight of old photos |
| `ROTATION_WINDOW` | `1.0` | Rotation tolerance (larger = more randomness) |
| `ORIENTATION_MISMATCH_WEIGHT` | `0.3` | Weight of a photo whose orientation differs from the frame |
| `DEFAULT_DISPLAY` | `epd13` | Panel assumed for previews (`epd7` or `epd13`) |
| `ROTATE` | `0` | 90/180/270 (counter-clockwise) when the frame hangs the other way round |
| `MAX_CROP` | `0.40` | Maximum share of the photo lost to cropping |
| `PALETTE` | `calibrated` | `calibrated` (measured colours) or `custom` (more saturated) |
| `USE_FACES` | `true` | Crop around faces |
| `METADATA_KEY` | `photoframe` | Asset metadata key where 0.1.x stored the counters (imported once) |
| `PUBLIC_URL` | `CLOUDRON_APP_ORIGIN` | Public URL of the app, only used in messages |
| `LOG_LEVEL` | `INFO` | Log level |

## Endpoints

| URL | Role |
| :--- | :--- |
| `/frame.bmp` | Image for the frame |
| `/status` | Current photo, buffer, last telemetry of the frame (battery…), warnings |
| `/preview/current.png`, `/preview/next.png` | Preview with the real colours of the panel |
| `/preview/asset/{id}.png?display=epd13` | On-the-fly render of any photo, to tune the settings (`&format=bmp` for the BMP) |
| `/healthz` | Health check (no authentication) |

## Selection

1. **Rotation**: only the photos shown fewer times than the minimum + `ROTATION_WINDOW` are candidates: the
   whole album goes by before a photo comes back.
2. **New photos**: among them, a never shown photo taken less than `FRESH_DAYS` days ago wins, the most recent
   first. A photo taken yesterday and added to the album shows up at the next pull.
3. **Recency**: otherwise, a draw weighted by the age of the photo (half-life `RECENCY_HALF_LIFE_DAYS`,
   floor `RECENCY_FLOOR`).
4. **Orientation**: a landscape photo on a portrait frame (or the other way round) weighs less
   (`ORIENTATION_MISMATCH_WEIGHT`), as it would be heavily cropped or shown with margins.

The counters live in `/app/data/stats.json`, one entry per photo:
`{"shown": 3, "lastShown": "2026-12-06T01:00:12+00:00"}`. They are not in Immich, which only lets
the owner of a photo write its metadata. Losing this file only restarts the rotation from zero.

Version 0.1.x stored them in the Immich asset metadata (`METADATA_KEY`): they are imported at the first start of
0.2.0, then never read again (the old metadata can stay, it is harmless).

## Image processing

The same processing as the image tool of the offline firmware web UI with its default settings
(`epdoptimize` library, "Spectra 6 Profil (kalibriert)" palette, automatic settings, Floyd-Steinberg): side by
side on the panel, it gives brighter and more natural photos than the processing of 0.3.0.

1. Immich **preview** of the photo, **including edits made in Immich** (crop, rotation): 1440 px on its shorter side
   by default, enough for both panels. Converted to sRGB using its ICC profile (smartphone photos are often
   Display P3).
2. Crop to the panel size, centred on the faces found by Immich. If cropping would lose more than `MAX_CROP` of
   the photo, the whole photo is shown with white margins.
3. Automatic exposure (half way to a mean luminance of 0.55, between -0.2 and +0.4 stop) and saturation (+15 %,
   more for dull photos).
4. S-curve: shadows unchanged, highlights compressed.
5. Lightness (L*) brought into what the panel can show (its measured black and white); saturated colours are
   moved less, so that they do not fade.
6. Floyd-Steinberg dithering of the sRGB values to the **measured colours** of the panel. Black and white photos
   (no colour at all) are dithered to black and white only, without a green or blue cast.
7. 4-bit BMP with the panel colour codes (0 black, 1 blue, 2 green, 3 red, 5 yellow, 6 white).

Well under a second per photo, done in advance. An unreadable photo is left out for 6 hours and another one is
prepared instead.

## Good to know

- **A single process**: the buffer and the lock live in memory; do not run several workers or replicas.
- `/app/data/cache` is only a buffer: it can be emptied, everything is computed again (the frame sends back the
  ETag of what it shows). `/app/data/stats.json` is state (the counters): keep it in the backups.
- **Every pull shows the next photo** (without `CHANGE_TIME`) — the button (or new batteries, which the
  firmware reports the same way) is a pull like any other. The new photo counts as shown, the one left is not
  penalised. If no photo is ready within a few seconds (Immich unavailable, pulls too close together), the
  frame keeps its photo: it comes back at its next interval. With `CHANGE_TIME` set, the photo changes once a
  day instead, and the button is the only way to get the next photo early.
- A single press also opens the Bluetooth setup mode of the frame; without a connection within 30 s, the frame
  downloads. A **double press** forces the download.
- The firmware reports a **power loss** (new batteries) with the same wake-up reason as a press
  (`X-OpenPaper-Wakeup: button`): new batteries change the photo too.
- `X-OpenPaper-Orientation` (shown in `/status`) tells on which side the frame stands: useful to choose `ROTATE`
  when it hangs in landscape. The firmware auto rotation only fixes 180° flips.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m tests.test_e2e      # end-to-end scenarios against a fake Immich
# SAMPLES_GLOB="/path/to/photos/*.jpg" to use real photos (synthetic images otherwise)

# inside the Docker image, as in CI (tests are not copied into the image)
docker build -t immich-openpaper .
docker run --rm --read-only --tmpfs /tmp --user 1000:1000 -v "$PWD/tests:/app/code/tests:ro" \
    immich-openpaper python -m tests.test_e2e
tests/smoke.sh immich-openpaper   # the container as the platform runs it, against a fake Immich

pip install ruff && ruff check .
```

Dependencies are pinned in `requirements.txt`, the base image by digest in the `Dockerfile`, the GitHub Actions
by commit: Dependabot proposes the updates every month, and CI tests them.

## Releasing

The CI (`.github/workflows/ci.yml`) lints, validates the Cloudron package, runs the tests inside the image and a
smoke test of the container on every push and pull request. On `main`, it publishes
`ghcr.io/naps/immich-openpaper:edge`. For a release:

1. Bump `version` in `CloudronManifest.json` and add a `[x.y.z]` section at the top of `CHANGELOG`.
2. Push a `vx.y.z` tag. The CI publishes `ghcr.io/naps/immich-openpaper:x.y.z`, adds the version to
   `CloudronVersions.json` on the default branch, and creates the GitHub release.

After the first release, make the GHCR package **public** (*Package settings → Change visibility*): Cloudron pulls
the image without credentials. The release job checks it and fails until then; re-run it afterwards.
The release job pushes to the default branch with the workflow token: allow it if the branch is protected.

## Credits

- [paperlesspaper offline firmware](https://github.com/paperlesspaper/paperlesspaper-firmware-offline): BMP format,
  HTTP protocol and the measured colours of the Spectra 6 panel.
- [Compact ICC Profiles](https://github.com/saucecontrol/Compact-ICC-Profiles) (CC0): Display P3 profile used in
  the tests.

## License

[MIT](LICENSE)
