# Airlock

**Closed Network LLM Archive.** Curate a list of LLMs, download exactly the variants
you want (original safetensors, GGUF quantizations), and keep them checksummed on
local drives.

Code lives here; **all data lives on the archive drives**.

![Airlock Home tab: model search, top models today and this week](docs/screenshots/home-light.png)

## Screenshots

| | |
|---|---|
| **Home, dark theme**: search, trending, abliterated models, torrent seeders, releases, news ![Home tab in dark theme](docs/screenshots/home-dark.png) | **Want list**: one checkbox per variant, with sizes ![Want list with checkboxes per variant](docs/screenshots/want-list.png) |
| **Queue**: one download at a time, with progress and resume ![Download queue with progress](docs/screenshots/queue.png) | **Library**: archived models, verification, torrent packaging ![Library of archived models](docs/screenshots/library.png) |
| **Torrents**: hybrid v1+v2 torrents built from archived models ![Torrent building progress](docs/screenshots/torrents.png) | |

Light, dark and automatic themes are available from the button in the top-right corner.

## Layout

| What | Where |
|---|---|
| Code | `~/Work/airlock` |
| Model files | `/mnt/archive-*/airlock/hf/<org>/<model>/<revision>/` |
| Catalog | `/mnt/archive-8tb/airlock/catalog.db`, copied to `/mnt/archive-4tb/airlock/` |
| Settings and token | `~/.config/airlock/config.toml` (mode 600, never committed) |

Each model folder contains `airlock-manifest.json` with its source link, exact
revision, license and the SHA-256 of every file, so the folders stay useful even
without Airlock.

## Use

- Web app: <http://127.0.0.1:8420> (also in the app launcher as **Airlock**)
- `airlock status` shows drives and catalog totals
- `airlock add <hf-link-or-id> ...` adds models to the want list
- `airlock init` prepares the drives and creates the catalog

The web app runs as a user service:

```
systemctl --user status airlock
systemctl --user restart airlock     # after code changes
journalctl --user -u airlock -f      # logs
```

## How it works

- **Want list**: add a repo, and each variant gets a checkbox. GGUF files are
  grouped by quantization, including split files. README and config files are
  copied with every variant.
- **No duplicates**: a repo already in the catalog isn't added again, whatever
  the link format, letter case or revision. You're told where it stands
  (on the want list, queued, downloading or archived), and Want buttons across
  the app show the same. If a new repo's weight files are byte-identical
  (same SHA-256) to another repo's, such as a re-upload, its card says so.
- **Queue**: one download at a time, since spinning disks slow down with parallel
  writes. Downloads resume from `.part` files and are hashed while writing, then
  checked against Hugging Face's SHA-256 for LFS files.
- **Placement**: a model's variants stay on one drive where possible; otherwise
  the drive with the most room wins. 50 GB is always left free.
- **Verify**: re-reads files and compares checksums. btrfs also checksums every
  block (run `btrfs scrub`).

## Torrent module

Built in, and switchable in **Settings**. In the Library, check archived items and
press **Make torrents**. Airlock:

- links the variant's files into `airlock/seed/<name>/` on the same drive (hardlinks:
  no extra space) and adds an `AIRLOCK.json` with the source, revision, license and
  SHA-256 of every file
- hashes it into a **hybrid v1+v2** torrent (`airlock/seed/<name>.torrent`) with the
  trackers from Settings
- shows the `.torrent` download and magnet link on the **Torrents** tab

Removing a torrent deletes only the package and `.torrent`; archived files stay.

## Home tab sources

Hugging Face (search, trending, releases), [Pirate Face](https://pirateface.co)
(seeder counts), [drforbin.ai](https://drforbin.ai) (catalog API) and the
[Closed Network](https://closednetwork.io) RSS feed. Refreshed hourly in the background.

## Roadmap

- v2: related-model discovery (GGUF and abliterated variants), drive health
  (SMART), scheduled verification and scrub, mirroring important models to both drives
- v3: seeding the torrent packages, downloading from magnet links, restoring models
  into LM Studio and Ollama

## Develop

```
uv sync
.venv/bin/airlock serve --port 8421 --no-background   # test copy: no downloads
```

## License

MIT. See [LICENSE](LICENSE).
