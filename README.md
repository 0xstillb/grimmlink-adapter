# GrimmLink Adapter

> Connect KOReader and Readest to an **unmodified Grimmory server**.

**Choose a language / เลือกภาษา:** [🇬🇧 English](README.en.md) · [🇹🇭 ภาษาไทย](README.th.md)

## Quick links

**Adapter 1.0.1 / Plugin 4.0.0** resolves paired-reader progress hashes against Grimmory before upload and improves upload failure diagnostics. Adapter 1.0.0 / Plugin 4.0.0 adds [verified routing without SSID, instant shelf checks, receipts and resumable downloads](docs/ADAPTER_V2_SPEC.md#adapter-100-reader-sync). Upgrade the Adapter before pairing Plugin 4.0. See [Thai](README.th.md) or [English](README.en.md) for installation, storage and edition recovery.

Adapter **0.8.0** and Plugin **3.7** introduced [Direct Connect, cached reading lists and queued uploads](docs/ADAPTER_V2_SPEC.md#adapter-080-paired-readers). Pair once in **Devices** and test the Adapter without waiting for Grimmory. Setup in [Thai](README.th.md) or [English](README.en.md).

Adapter **0.5.0** and Plugin **3.4** add [Delta Sync and read-only Magic Shelves](docs/ADAPTER_V2_SPEC.md#adapter-050-shelf-sync). Select multiple shelves in **My Shelves**, review **Preview Changes**, then use **Sync Shelves**. Overlapping books share one sequential download.

Adapter **0.4.0** and GrimmLink **3.3** add [Continue Reading](docs/ADAPTER_V2_SPEC.md#adapter-040-continue-reading). Open a verified local copy or check the selected regular shelf. All downloads stay in Shelf Sync.

Adapter **0.3.0** and GrimmLink **3.2** add **Sync Center**, regular shelf previews, and local and server position history. Open **Devices** at `/api/grimmlink/v2/local/metadata#devices` to review recent progress uploads. See the [activity contract](docs/ADAPTER_V2_SPEC.md#adapter-030-reader-activity).

Adapter **0.2.0** and GrimmLink **3.1** add opt-in shelf snapshots and guarded progress updates. The existing V2 list response stays available to older clients. See the [reader sync contract](docs/ADAPTER_V2_SPEC.md#adapter-020-reader-sync).

- 🖥️ Run on this computer: open **[http://localhost:8085](http://localhost:8085)** after starting the Adapter.
- 🍓 Fresh Raspberry Pi install: follow the [English](README.en.md#fresh-install-on-a-raspberry-pi) or [Thai](README.th.md#ติดตั้งใหม่บน-raspberry-pi) guide.
- 📱 Connect a reader on your home network: use `http://<Pi-LAN-IP>:8085` in its GrimmLink/Adapter URL setting.
- 🌐 Access from outside home: use the Pi's Tailscale IP; do not expose port `8085` to the public Internet.

The Adapter keeps reader APIs compatible with Grimmory, stores its own cache and sync state in SQLite, and provides a local Metadata setup and diagnostics page. It does not replace Grimmory or write directly to Grimmory's database.

The Pi Compose example uses the GHCR `latest` image tag. CI publishes a new `latest` image after a successful `main` build or version release; update the Pi with `docker compose pull` and `docker compose up -d`.

For source code, configuration details, reader setup, updates, backups, and troubleshooting, use the language guide above. The Pi Compose example is [`deploy/pi-compose.yml`](deploy/pi-compose.yml); environment variable examples are in [`.env.example`](.env.example).

## Local addresses

| Where the client runs | URL to enter |
| --- | --- |
| Browser on the same computer as the Adapter | `http://localhost:8085` |
| Readest/KOReader on another device in the house | `http://<computer-or-Pi-LAN-IP>:8085` |
| Device connected to the home network through Tailscale | `http://<Pi-Tailscale-IP>:8085` |

`localhost` always means **the device you are using**. A reader on a separate device cannot use `localhost` to reach an Adapter running on your PC or Pi.
