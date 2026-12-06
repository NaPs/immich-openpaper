This app has no web interface: it serves one image a day to a paperlesspaper OpenPaper frame
running the offline firmware.

1. Create an Immich API key (*Account Settings → API Keys*) with an account that can see the album
   (its owner or a member), with the read-only permissions `album.read`, `asset.read`, `asset.view` and `face.read`.
2. Open the **File manager** of this app, edit `/app/data/env` (set `IMMICH_URL`, `IMMICH_API_KEY`,
   `IMMICH_ALBUM` and `TIMEZONE`), then **restart** the app.
3. In the frame settings (offline firmware Web UI, *Gerät* tab), set:
   * Download URL: `$CLOUDRON-APP-ORIGIN/frame.bmp`
   * HTTP Auth user and password: `FRAME_USER` and `FRAME_PASSWORD` from `/app/data/env`
     (a password was generated at installation)
4. Check `$CLOUDRON-APP-ORIGIN/status` and `$CLOUDRON-APP-ORIGIN/preview/next.png` with the same login.
