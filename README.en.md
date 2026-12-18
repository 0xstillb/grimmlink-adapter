# GrimmLink Adapter · English

[🇬🇧 English](README.en.md) · [🇹🇭 ภาษาไทย](README.th.md) · [← Project overview](README.md)

## ✨ What it does

### Sync changes under development

Progress and metadata operations reuse a verified identity within one request. Book API updates skip a second status lookup for books already marked `READING`. First-position updates still check the current status before changing it and confirm the result afterward.

Paired readers pull metadata with their existing device credentials. Supply `bookId` or `bookHash` and use `bookFileId` to scope the cursor. HTTP 202 means an upload is queued. Check the receipt for delivery. See the [release checklist](docs/RELEASE_CHECKLIST.md).

### Adapter 1.0.0 and Plugin 4.0.0

Upgrade the Adapter first. Back up the SQLite database, encryption key and KOReader settings before upgrading. Keep your previous plugin folder outside KOReader's plugins directory. Extract the new ZIP into plugins and restart KOReader. The previous KOSync login remains available. Paired mode in 4.0 needs Adapter 1.0 and KOReader with ffi/sha2 and a system random source.

- **Auto** uses signed probes without SSID or location access. It races two numeric HTTP IPv4 addresses. Hostnames and HTTPS use ordered checks. Set `READER_LAN_URL` and `READER_TAILSCALE_URL` on the Adapter to offer both at pairing, or set **Remote URL** manually. Only approve two addresses of the same trusted server. A signed probe authenticates the response. It does not encrypt subsequent HTTP traffic. Use a trusted private network or HTTPS.
- **Sync Shelves** compares the previous successful inventory with the Adapter index. It can skip a full local scan for up to one day when the server snapshot is at most three minutes old. Use **Force Full Sync** for a live recheck. Auto shelf sync on wake defers bulk downloads at or below 15% battery when the reader reports that it is unplugged.
- **Retry Failed Downloads** can resume an interrupted transfer from the saved prefix. The Adapter rereads the upstream file and sends the remaining bytes. The reader checks SHA-256 before accepting the file. Leave room for a second temporary copy. Downloads remain sequential.
- **Sync Center → Library Repair** checks selected shelves, reports usage and missing or altered files and lists identical copies by count. A repair downloads a new copy after confirmation. Previously downloaded files without a saved checksum have limited verification.
- **Book Updates** keeps the original file. Detection uses the primary file ID, size and optional upstream hash or modification field. An in-place replacement of identical size can be missed if no revision is available. For managed EPUBs, close both books and use **Copy reading data** before opening the new copy. Copying requires a matching position, text and CFI for all saved anchors and no destination sidecar. **Restore original** switches the mapping back and keeps both files.
- **Devices** shows the last reported inventory and queue counts per reader. **Sync Pending** polls upload receipts for confirmed delivery. The last connection result is a snapshot.

#### Pairing

1. Sign in to the Adapter at `/api/grimmlink/v2/local/metadata` and connect the background account once. Open **Readers** and generate a six-digit pairing code. If exactly one account is linked, an automatic session can manage its readers. If several accounts are linked, automatic sessions require account confirmation.

   With one linked account, anyone who can access the Adapter UI can generate pairing codes and revoke readers. Restrict Adapter access to a trusted private network.
2. In KOReader open **GrimmLink → Settings → Connection → Pair Device**. Enter the trusted Adapter address and code within five minutes. A bare IPv4 address uses HTTP port 8085. Prefer HTTPS. Only use HTTP on a trusted private LAN or Tailscale connection.
3. Check **My Shelves** after switching accounts. Use **Test Connection** to see the Adapter response and the last background Grimmory check independently. In **Auto** mode, only approve a Remote URL belonging to the same Adapter.

A paired reader can reach the Adapter even during a Grimmory outage. Shelf and Continue Reading caches show their age. Use **Force Full Sync** to fetch a fresh shelf. Book files still download one at a time. Cleanup and manual conflict decisions require live data.

The Adapter retries queued positions, ratings, bookmarks and annotations in the background. **Sync Pending** checks for confirmation and resends locally retained changes. A queued change is still waiting for Grimmory. Keep the reader settings private. Revoking a reader in **Devices** cancels its pending Adapter uploads. Pairing uses the official book progress API and requires the EPUB converter for XPointer positions. Keep **KOSync Login** if you rely on native KOSync mirroring.

### Shelf Sync

Adapter **0.5.0** and Plugin **3.4** support multiple regular and read-only Magic Shelves. Select them in **My Shelves**. Saving only changes your selection. **Preview Changes** shows the combined plan. **Sync Shelves** downloads missing books one at a time and keeps local copies by default. If Magic Shelves are unavailable, regular shelves can still sync and file cleanup pauses.

Delta Sync reduces transfers to the reader after a successful first sync. The Adapter still reads the complete upstream shelf. **Settings → Shelf Sync → Force Full Sync** requests a fresh list and reuses tracked copies. See the [API contract](docs/ADAPTER_V2_SPEC.md#adapter-050-shelf-sync).

Adapter **0.4.0** and Plugin **3.3** add **GrimmLink → Continue Reading**. Browse up to 20 recently read books with READING or RE_READING status. The plugin checks the selected book's primary file and local hash before opening. Enable read-only hash lookup on the Adapter for first verification. Previously verified copies can be reopened offline.

Choose **Check Shelf Sync** for a missing book. **Add to Shelf** changes the selected regular shelf on Grimmory immediately. **Verify and Sync** reviews and syncs the entire shelf. Cancelling the preview leaves any confirmed addition on the server. Opening the list never downloads files.

Adapter **0.3.0** and Plugin **3.2** add **GrimmLink → Sync Center**. Preview a regular shelf before syncing or open a book and choose **Progress History**. The plugin can restore local positions offline. **Load Adapter History** retrieves up to 25 successful uploads per book from this account.

Open `/api/grimmlink/v2/local/metadata#devices` to see the last progress request and last successful upload for up to 32 readers. Recording starts with migration 016. A device that has stopped sending updates may still appear here.

With Adapter **0.2.0** and GrimmLink **3.1**, regular shelf pages share a single full book-list read per normal sync. A conflicting upload waits for review. Open the book and select **Sync Reading Progress**. Use **Retry Failed Downloads** in the completion dialog or **Shelf Sync Settings** to retry only missing downloads.

GrimmLink Adapter connects KOReader and Readest to a **stock, unmodified Grimmory server**. It translates reader requests, syncs reading data, and hosts a private setup page for Metadata automation and diagnostics.

- 📚 Sync shelves, reading progress/status, bookmarks, highlights, ratings, and reading sessions supported by the configured reader/plugin.
- 🔐 Readers authenticate with their own KOReader/Grimmory credentials. The Metadata page uses a Grimmory account once to connect its background account.
- 🗃️ Adapter cache, credentials, retry state, and sync bookkeeping are stored in its own SQLite data volume.
- 🧭 OPF and JSON sidecars can be used as metadata sources. The Pi Compose example writes metadata through Grimmory's API and mounts the book/NAS folder read-only.
- 🚫 The Adapter does not replace Grimmory, write directly to Grimmory's MariaDB, or require a public Internet port.

## 🚀 Pick how to run it

| Setup | Best for | Reader URL |
| --- | --- | --- |
| Local Python | Trying it on Windows/macOS/Linux or same-computer access | `http://localhost:8085` |
| Raspberry Pi Docker | Always-on home sync for devices on LAN/Tailscale | `http://<Pi-IP>:8085` |

> **About localhost:** `localhost` points back to the device where the app is running. A Readest/KOReader device must use the host computer's LAN IP, the Pi's LAN IP, or its Tailscale IP.

## 🖥️ Run locally on Windows/macOS/Linux

### Requirements

- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Grimmory reachable from this computer (default: `http://localhost:6060`)

### Install and start

```bash
git clone https://github.com/0xstillb/grimmlink-adapter.git
cd grimmlink-adapter
uv sync
```

Create `.env` from the template:

```powershell
# Windows PowerShell
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

Edit `.env` and set at least:

```dotenv
GRIMMORY_BASE_URL=http://localhost:6060
ADAPTER_HOST=0.0.0.0
ADAPTER_PORT=8085
GRIMMORY_DB_ENABLED=false
```

Then start the Adapter:

```bash
uv run python -m grimmlink_adapter.main
```

Open **[http://localhost:8085](http://localhost:8085)**. The root redirects to the Metadata page at `/api/grimmlink/v2/local/metadata`.

### Use it from another device

Find this computer's LAN IP and enter `http://<computer-LAN-IP>:8085` in the reader's Adapter/GrimmLink URL setting. Allow TCP port `8085` through the computer's firewall for your private LAN only. If accessing from outside, connect through Tailscale and use the computer's Tailscale IP. Do not port-forward `8085` from the router.

If Grimmory is not on this computer, set `GRIMMORY_BASE_URL` to a URL reachable **from the Adapter process**. For example, use the Grimmory host's LAN IP instead of `localhost`. In Docker, `localhost` points to the Adapter container itself; use the Grimmory service name on a shared Docker network or a host-reachable address.

## 🍓 Fresh install on a Raspberry Pi

This installs **only the Adapter**. It assumes Grimmory, MariaDB, Docker Compose, and the NAS mount already exist on the Pi. Use a 64-bit Raspberry Pi OS/Docker host.

### 1. Create the Adapter folder and data volume

```bash
sudo mkdir -p /opt/grimmlink-adapter
cd /opt/grimmlink-adapter
sudo curl -fsSL https://raw.githubusercontent.com/0xstillb/grimmlink-adapter/main/deploy/pi-compose.yml -o compose.yml
sudo docker volume create grimmlink_adapter_data
```

The named volume preserves Adapter state across container recreation and upgrades.

### 2. Create the private `.env`

```bash
sudo nano .env
```

Add these values, replacing the examples:

```dotenv
GRIMMLINK_ADAPTER_IMAGE=ghcr.io/0xstillb/grimmlink-adapter:latest
LAN_IP=192.168.1.50
NAS_ROOT=/mnt/nas/books
GRIMMORY_DB_HOST=172.18.0.2
GRIMMORY_DB_USER=grimmlink_readonly
GRIMMORY_DB_PASSWORD=replace-with-a-strong-password
GRIMMORY_DB_NAME=grimmory
GRIMMORY_DB_PORT=3306
```

- `LAN_IP`: reserve a stable address for the Pi in your router.
- The Pi Compose file listens on `0.0.0.0` so both LAN and Tailscale interfaces can reach it. Restrict TCP `8085` with the Pi firewall to trusted networks; do not forward it from the router.
- `NAS_ROOT`: the **existing host path** where Grimmory can read the books. The Adapter mounts it read-only at `/imports`.
- `GRIMMORY_DB_HOST`: an address reachable from the Pi's host-network Adapter container for MariaDB. It is not necessarily the Grimmory web/API address. If unsure, inspect the MariaDB container/network on the Pi and use the address that accepts the dedicated read-only account.
- `GRIMMORY_DB_USER` / `PASSWORD`: a dedicated MariaDB account with **SELECT-only** access. Do not use Grimmory's database admin account.
- `GRIMMLINK_ADAPTER_IMAGE`: GHCR image to run. The default `latest` tag is published for successful `main` builds and version releases, after validation passes. For a pinned rollout, replace `latest` with an exact published version or commit tag.

The database lookup is needed to resolve some first-time reader book hashes on stock Grimmory. It is read-only. Keep `.env` private:

```bash
sudo chmod 600 .env
```

### 3. Start the Adapter

```bash
sudo docker compose -f compose.yml config
sudo docker compose -f compose.yml pull
sudo docker compose -f compose.yml up -d
```

Check it:

```bash
sudo docker compose -f compose.yml ps
sudo docker compose -f compose.yml logs --tail=100 grimmlink-adapter
curl -fsS http://127.0.0.1:8085/healthcheck
curl -i http://127.0.0.1:8085/readyz
```

`/healthcheck` reports whether the Adapter process is alive. `/readyz` returns `200` when Grimmory is reachable and `503` while Grimmory is still starting or unavailable. A `503` from `/readyz` does not mean the Adapter needs a restart.

### 4. Open the page and connect readers

- On the Pi itself: **[http://localhost:8085](http://localhost:8085)**
- On a device at home: **`http://<Pi-LAN-IP>:8085`**
- Away from home with Tailscale: **`http://<Pi-Tailscale-IP>:8085`**

For KOReader and Readest, set the GrimmLink/Adapter server URL to the Pi address above. Do not enter `localhost` on a separate reader device. Keep router port-forwarding disabled; use Tailscale for remote access.

## ⚙️ First-time setup and settings

### Reader sync

1. Open the reader's GrimmLink/Adapter settings.
2. Set its server URL to the Adapter address. Example: `http://192.168.1.50:8085`.
3. Sign in with the reader's existing KOReader/Grimmory account credentials, then run the plugin's shelf refresh/sync.

Use the IP address reachable from that reader: `localhost` for the same computer only, Pi LAN IP at home, or Pi Tailscale IP when connected remotely.

### Metadata UI

1. Open `http://<Adapter-address>:8085/` and sign in with the Grimmory account used to manage the Library.
2. In **Setup**, connect the background account once. Normal visits can reuse its short-lived Metadata-only session.
3. In **Diagnostics**, run the checks. Resolve any failed Grimmory API, database identity lookup, NAS-root, or mDNS check before relying on automation.
4. In **Metadata**, load the Library and map each Grimmory Library path to the correct mounted NAS root/folder. For the Pi Compose example, the mount is `/imports`.
5. Choose the source preference/fields and save the Library policy. For a file-by-file review, scan, preview the changes, and explicitly apply them.

The worker can process new books automatically when Auto is enabled. Existing books may need a one-time backfill. The Pi Compose example uses API-only metadata writes and never writes into the read-only NAS mount. Metadata source selection can use OPF with JSON sidecar fallback when the chosen Library policy allows it. Cover changes may remain pending when Grimmory has no safe supported upload route.

### Dashboard

Open `/api/grimmlink/v2/local/metadata` and select **Overview** to see the libraries available to your account. Select a library name to open its settings and history, its interval to edit the schedule, or **Sync Now** to fill missing metadata fields for that library. Start shelf downloads and reading position sync on the reader.

Press **SYNC** on the full-screen visual to choose a configured library and confirm a missing-field sync. **Libraries** jumps directly to the list. Select the activity label to open details. Progress measures books checked in the current run.

The three rates are per-second averages over the last 10 seconds for the signed-in account. **SCAN** counts checked books and discovered metadata sources and expands the shape. **SYNC** counts synced books, shelf inventory checks, completed reader transfers and sync operations and deforms the surface. **WRITE** counts successful metadata updates and brightens the particles. Combined activity controls the glow. One book can contribute to all three counters. The Adapter retains only short-lived counters in memory. Live transfer status is sampled, so very short jobs can finish between updates.

Switch between liquid chrome, particle vortex and wireframe, or enable **Reduce motion** in visual settings. Rendering runs in the browser and pauses offscreen or in a background tab. No audio or microphone access is used. The Adapter serves the fonts locally.

### Automatic library scans

- Auto is opt-in per library. The default interval for a new policy is 15 minutes. Existing saved intervals stay in effect. Choose 30 or 60 minutes for a library that rarely changes.
- The worker staggers simultaneous deadlines. For example, five libraries set to 15 minutes initially start about three minutes apart. Manual requests take priority. Reader transfers defer automatic batches, and the worker saves a book already in progress before yielding.
- Each pass still lists the Grimmory catalog and checks NAS paths, file attributes and sidecar names. Unchanged books with a resolved result skip source parsing and detail lookups. A changed file or policy, unresolved write, or expired check (24 hours) requires rechecking. Several consecutive unchanged results can share one database commit.
- After the first scan, consecutive unchanged passes double the interval from 15 to 30 and then 60 minutes. A detected change returns that library to its configured interval. An explicitly longer interval stays in effect. New files are detected on the next pass.

### Important environment variables

| Variable | Purpose | Example |
| --- | --- | --- |
| `GRIMMORY_BASE_URL` | Grimmory API address from the Adapter's network namespace | `http://localhost:6060` on local host; `http://<Pi-LAN-IP>:6060` in Pi host-network Compose |
| `ADAPTER_HOST` / `ADAPTER_PORT` | Adapter bind address and port | `0.0.0.0` / `8085` |
| `GRIMMORY_DB_ENABLED` | Enable optional read-only book/hash lookup | `true` on Pi Compose |
| `GRIMMORY_DB_HOST`, `USER`, `PASSWORD` | Dedicated SELECT-only MariaDB lookup credentials | Set privately in `.env` |
| `SQLITE_DB_PATH` | Adapter cache/outbox database | `data/grimmlink_adapter.db` locally; persistent volume on Pi |
| `METADATA_IMPORT_ROOTS` | Folders visible to the Metadata UI | `[]` locally; Pi Compose uses `[/imports]` |
| `METADATA_BATCH_SIZE` | Books per batch (1–50). Auto processes at most 5 when reader uploads are due. | `20` |
| `METADATA_BATCH_SECONDS` | Time budget per processing batch (0.25–60 seconds). The worker finishes and saves the current book before yielding. | `5` |
| `METADATA_CPU_TARGET_PERCENT` | Soft CPU target relative to one core. Metadata work yields between pages and books. Set 100 to disable pacing (10–100). | `50` |
| `METADATA_INGESTION_MODE` | Metadata write path | `api_only` keeps writes in Grimmory's API |
| `METADATA_FALLBACK` | Optional output-sidecar behavior | `none` disables output-sidecar fallback |
| `MDNS_ENABLED` | Advertise `grimmlink.local` on the local network | `true` |

See [`.env.example`](.env.example) for advanced timeout, TLS, and metadata settings. Changes to `.env` require restarting the Adapter process/container.

### Paired reader recovery

With `readerRecoveryV1`, manual sync retries failed receipts after the cause has been fixed. HTTP 202 still means queued. Poll for the final receipt before clearing the local change. Device endpoints under `/api/grimmlink/v2` require that reader's own bearer grant.

| Request | Effect |
| --- | --- |
| `GET /device/uploads/issues?after=0` | Up to 50 failed or conflicting receipts. Pass the last sequence as the next cursor. |
| `POST /device/receipts/{receipt}/retry` | Requeue the encrypted original if no newer upload exists for the same device, target and kind. A pending receipt is unchanged. |
| `POST /device/receipts/{receipt}/resolve` | Acknowledge only a reviewed position conflict. This does not change Grimmory. |

The worker retains unresolved operations. Hourly maintenance removes completed and resolved receipts after 30 days in small batches. The newest receipt is kept if needed to prevent replay of an older failed change. SQLite uses a passive WAL checkpoint.

## 🔄 Update and backup

The Pi Compose file defaults to `latest` and checks the registry for it whenever the service is brought up. To fetch and apply the newest published image, run:

```bash
sudo docker compose -f compose.yml pull grimmlink-adapter
sudo docker compose -f compose.yml up -d --no-deps grimmlink-adapter
sudo docker compose -f compose.yml ps
```

Back up `.env` and the `grimmlink_adapter_data` Docker volume together. The volume contains SQLite state and the Metadata encryption key; losing the key may require reconnecting background/linked accounts. Keep both the backup and `.env` private. Do not remove the volume when updating the container.

## 🛠️ Troubleshooting

| Symptom | Check |
| --- | --- |
| Reader cannot connect | Verify URL uses the Pi/computer LAN IP and port `8085`, confirm the Adapter is running, and allow TCP `8085` on the private LAN firewall. |
| Works in browser on Pi but not on reader | The reader cannot use `localhost`; use the Pi LAN IP or Tailscale IP. |
| `/healthcheck` works but `/readyz` is `503` | Grimmory is still starting or unreachable. Check `GRIMMORY_BASE_URL` and Grimmory logs; Adapter startup does not depend on Grimmory. |
| Metadata cannot find files | Confirm `NAS_ROOT` exists on the Pi, the NAS is mounted, and the Library mapping points to the correct `/imports` subfolder. |
| Hash/book lookup fails | Confirm the MariaDB address is reachable and the configured account has the required SELECT-only grants. |
| Container exits after a config change | Run `docker compose -f compose.yml config` and inspect `docker compose -f compose.yml logs --tail=100 grimmlink-adapter`. |

Useful endpoints:

- Local metadata page: `/` or `/api/grimmlink/v2/local/metadata`
- Liveness: `/healthcheck`
- Grimmory readiness: `/readyz`
- API schema for local development: `/docs`

## 🔒 Network and data safety

- Do not expose port `8085` to the public Internet or forward it on the router.
- Use a private home LAN or Tailscale for readers and the Metadata UI.
- Keep `.env`, SQLite, and its encryption key private; back them up together.
- The Pi Compose example mounts `/imports` read-only and uses Grimmory's API for writes. The Adapter never writes directly to MariaDB.
- Keep one Adapter worker/replica unless a shared session store is added.

## 📖 More documentation

- [Adapter specification](docs/ADAPTER_V2_SPEC.md)
- [Reader and server end-to-end checklist](docs/E2E_CHECKLIST.md)
- [Operations handoff](docs/HANDOFF.md)
- [Upstream API performance notes](docs/UPSTREAM_PERFORMANCE.md)
