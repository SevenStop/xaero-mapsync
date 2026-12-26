Note: this project is mostly vibe-coded and I'm sure there's room for improvement, but in particular the Python merging script for Xaero map files is one of a kind as far as I know so I wanted to publish it.

# Xaero MapSync

Share your [Xaero's World Map](https://modrinth.com/mod/xaeros-world-map) with the other players on your Minecraft server. One player runs the sync server, everyone runs the client, and everybody ends up with the same map: all chunks anyone has explored, in their latest known state.

## Quick start

You need [Python 3.10 or newer](https://www.python.org/downloads/). Download this repository (**Code → Download ZIP**, or `git clone`), then:

**One person hosts.** Run `start_server.bat` (Windows) or `./start_server.sh` (Linux, macOS). The first start installs what it needs, asks for a port and password, and tells you what to give the others. Forward that TCP port to your computer on your router.

**Everyone syncs, including the host.** Run `start_client.bat` or `./start_client.sh`. The first start asks for the server address (the host uses `localhost`) and password, and finds your map folders for you. Leave the window open while you play; it syncs every 30 minutes.

Everyone should use the same version of Xaero's World Map, since older versions cannot open maps saved by newer ones.

### Client options

| Command | What it does |
|---|---|
| `start_client.bat` | Sync now, then keep syncing |
| `start_client.bat --once` | Sync once and exit |
| `start_client.bat --check` | Test address, password and map folder without changing anything |
| `start_client.bat --setup` | Answer the setup questions again |

`start_server.bat --setup` does the same for the server.

### Without the start scripts

```bash
python -m venv venv
venv\Scripts\activate              # Linux/macOS: source venv/bin/activate
pip install -r server/requirements.txt
python server/server.py            # host
python client/client.py            # players
```

## Which version of a chunk wins

The server keeps a **golden copy** of the map and merges chunk by chunk.

- A chunk the server does not have is always added. Nothing is ever deleted.
- If you revisit a place and it has changed, your new version replaces the server's, and the others receive it.
- If your copy is merely out of date, it never overwrites somebody's newer version. The server remembers which version you last had, so it can tell the difference.
- If two players both saw a chunk change since they last synced, the most recently saved file wins.
- The first time you sync a region the server already has, you only fill its gaps, because there is no way to tell whose version is newer.

**Playing while syncing.** Xaero keeps the area around you in memory and may write it back over freshly synced files. MapSync notices that the game is open and does not mistake those leftovers for new exploration. Rejoin the server to see newly synced parts of the map. (With the companion Fabric mod, which is not in this repository, the map pauses and reloads by itself.) While the game is open without that mod, a chunk that changes *back* to exactly how it looked before is not picked up until you see it again after a sync with the game closed.

## Undoing damage

**Server.** The golden copy is backed up to `server/golden_backups` at startup and every 24 hours, whenever something changed. To go back, stop the server, replace the *contents* of `server/golden` with those of a backup, and start it again. Players' newer versions of those chunks will not flow back in by themselves.

**Client.** Before a sync changes any of your files, the old versions go to a new folder in `client/backups`. To undo that sync, stop the client and copy the folder's contents over your map folder.

## Settings

Setup writes `server/server.env` and `client/client.env`. Every setting is explained in the `.env.example` file next to it. Relative folders are relative to that file.

| Server setting | Default | |
|---|---|---|
| `HOST` | `0.0.0.0` | Address to listen on; `127.0.0.1` for this computer only |
| `PORT` | `8765` | Port to listen on |
| `SYNC_PASSWORD` | none | Password players need. **Without one, anyone who finds the server can change the map** |
| `GOLDEN_COPY_DIR` | `./golden` | The shared map |
| `BACKUP_DIR`, `MAX_BACKUPS` | `./golden_backups`, `10` | Where backups go and how many to keep |
| `BACKUP_INTERVAL_HOURS` | `24` | Time between backups; `0` for only at startup |
| `MAX_UPLOAD_MB` | `64` | Largest upload accepted |

| Client setting | Default | |
|---|---|---|
| `SERVER_URL` | | Address of the server, e.g. `http://example.com:8765` |
| `SYNC_PASSWORD` | none | The server's password |
| `PLAYER_ID` | `Player` | Your name in the server's log |
| `MAP_DIR` | | Your map of this server: `.minecraft/xaero/world-map/Multiplayer_<address>` |
| `SYNC_INTERVAL_MINUTES` | `30` | Time between syncs |
| `BACKUP_DIR`, `MAX_BACKUPS` | `./backups`, `20` | Where replaced files go and how many syncs to keep |
| `MOD_RELOAD_PORT` | `25566` | Port of the companion mod |
| `MANIFEST_TIMEOUT_SECONDS` | `90` | How long to wait for the server to compare maps |

The connection is plain HTTP: the password keeps strangers out, but someone who can watch your network traffic could copy it. Put the server behind an HTTPS reverse proxy if that matters to you.

## Upgrading from the first version

Update the server before the clients. Old clients keep working with a server that has no password, but they only fill gaps, as before. Existing `.env` files and golden copies are used as they are, and `*.zip.mtime` and `*.zip.sha256` files are no longer needed. The client's old full backups (`client/backups/backup_*`) are no longer pruned; delete them when you no longer want them.

## Merging two files by hand

```bash
python merge_xaero.py --base a.zip --patch b.zip --output merged.zip
```

Where both files have a chunk, the one from `--patch` is used; add `--keep-base` for the opposite. It needs nothing but Python.

## For developers

```
server/server.py          HTTP API, settings, setup
server/golden_store.py    golden copy, version history, backups, who wins
server/merge_regions.py   reads, merges and writes Xaero region files
client/client.py          the whole client
render_xaero.py           renders a region to PNG (needs Pillow and a BlockLookups.cpp)
tests/                    python tests/run_all.py
```

A sync goes: the client sends the hash of every region file; the server answers which to upload and download; uploads are merged; downloads are first stored next to their destination, then swapped in together. Files the game saved in the meantime are left for the next sync.

`merge_regions.py` reads save versions from 1.0 up to 7.8 and writes 7.8. It refuses anything newer rather than guess.
