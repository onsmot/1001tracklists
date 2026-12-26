# Plexamp, TG Drive & VK Sync

Operational guide for running SetCast in **Plexamp-only mode** (`/music/sets`), syncing VK publics into Plexamp (`/music/vk`), and maintaining the one-time VK QR-login session in `setcast-camoucat` for full albums (11+ tracks).

---

## 1. Storage & Plex Library Layout

- Keep libraries strictly separated with `Artist / Album / Track` folder depth (do **not** add `{Genre}/` folders — Plex Music breaks artist/album grouping).
  - DJ sets: `<TGDRIVE_MUSIC_PATH>/sets/<Primary Artist>/<Album>/` (mapped to `/music/sets` in Plex)
  - VK tracks/albums: `<TGDRIVE_MUSIC_PATH>/vk/<Album Artist>/<Album>/` (mapped to `/music/vk` in Plex)
- In Plex Web -> Library -> **Edit** -> **Advanced**:
  - Set **Prefer local metadata = ON** for both `sets` and `vk` (so ID3v2.3 `TCON` semicolon-delimited genres, `TPUB` label, `TDRC`/`TDOR` release date, and embedded `APIC` covers are used directly).
- Use `PlexOnlineToken` from Plex `Preferences.xml` for `PLEX_TOKEN` (not the temporary browser `myPlexAccessToken`).
- Protect VPS disk space when mounting TelDrive with `--vfs-cache-mode full`: add **`--vfs-cache-max-size 40G`** to the host `rclone mount` command.

---

## 2. Deploying `camoucat` & `vk-sync`

- **Build and start:**

```bash
docker compose up -d --build camoucat vk-sync
```

- **Check logs:**

```bash
docker logs --tail 60 setcast-camoucat && docker logs --tail 60 setcast-vk-sync
```

*(Promtail ships logs from `setcast`, `setcast-bgutil`, `setcast-camoucat`, and `setcast-vk-sync` to Loki / Grafana.)*

---

## 3. One-Time VK QR Login (Required for Full Albums / Playlists 11+)

VK invalidates copied desktop `remixsid` cookies across IPs via `login.vk.com` (`slogin`). Creating the session directly inside `setcast-camoucat` binds it to the VPS IP and stores it in the persistent `camoucat_data:/data/vk_storage_state.json` volume (mode `0600`).

*(If `CAMOUCAT_AUTH_TOKEN` is set in `.env`, add `-H "X-Camoucat-Token: $CAMOUCAT_AUTH_TOKEN"` to every `curl` call below.)*

- **Step 1 — start QR login session:**

```bash
curl -sS -X POST http://127.0.0.1:8191/vk/qr-login/start -H "Content-Type: application/json" -d '{}'
```

- **Step 2 — save QR code PNG and scan with the VK mobile app:**

```bash
sleep 5 && curl -sS http://127.0.0.1:8191/vk/qr-login/qr.png -o /tmp/vk_qr.png
```

Copy `/tmp/vk_qr.png` locally (e.g. `scp`) and scan it with the VK app. To abort early, call `POST http://127.0.0.1:8191/vk/qr-login/cancel`.

- **Step 3 — verify session and test a playlist:**

```bash
curl -sS http://127.0.0.1:8191/vk/status
```

```bash
curl -sS -X POST http://127.0.0.1:8191/vk/playlist -H "Content-Type: application/json" -d '{"owner_id":"-224082904","playlist_id":"135"}' | head -c 600
```

- **Expected result:** `{"authenticated": true, ...}` from `/vk/status`, and `{"ok": true, "tracks": [...]}` from `/vk/playlist`.

---

## 4. Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| `Camoucat VK session unavailable (vk_not_authenticated)` | QR login was never completed | Run Section 3 (`qr-login/start` -> scan `/tmp/vk_qr.png`). |
| `Camoucat VK session unavailable (vk_session_expired)` | VK invalidated the browser session | Re-run Section 3; meanwhile `vk-sync` falls back to up to 10 attached MP3s per post. |
| `ffmpeg HLS conversion failed` | Expired stream URL or network timeout | Check `docker logs --tail 60 setcast-vk-sync`; track is retried on the next cycle. |
| New tracks written, not visible in Plex | Missing `rclone` VFS refresh or wrong `PLEX_VK_SECTION_ID` | Verify `TGDRIVE_MUSIC_PATH` mount (`:rslave`), `PLEX_VK_MOUNT_PATH=/music/vk`, and `PLEX_TOKEN`. |
| Old retro tracks appearing in library | `VK_MAX_RELEASE_AGE_DAYS=0` or post lacks `Release Date:` | Set `VK_MAX_RELEASE_AGE_DAYS=365` in `.env` and restart `vk-sync`. |

!!! note "Privacy rule"
    `services/vk-sync/sync.py` strips `COMM`, `WOAR`, and `WXXX` ID3 frames and never writes VK public names, IDs, or URLs into folder paths, tags, or playlists.
