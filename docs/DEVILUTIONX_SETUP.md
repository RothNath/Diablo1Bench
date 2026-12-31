# Live DevilutionX + DAPI Setup Guide

`Diablo1Bench` contains **zero copyrighted Diablo 1 game assets**. To run live full-game evaluations (all 48 levels across Normal, Nightmare, and Hell) against the real **DevilutionX** engine, build DevilutionX with upstream DAPI PR `#7983` and supply your own legally obtained `DIABDAT.MPQ` (e.g. from GOG.com).

---

## 1. Get DevilutionX + DAPI (`NiteKat/devilutionX` PR `#7983`)

### Option A: Download Prebuilt Official Binaries (Recommended for Protocol v1)

Protocol `v1` pins the exact SHA-256 hashes of the official prebuilt Linux (`x86_64`), Windows (`x64`), and macOS (Apple Silicon `arm64`) binaries (containing **zero copyrighted Diablo assets**). Download the archive for your OS from the [`engine-v1-dapi`](https://github.com/RothNath/Diablo1Bench/releases/tag/engine-v1-dapi) GitHub Release:

- **Linux (`x86_64`, Ubuntu 24.04):** `devilutionx-dapi-linux-x86_64.tar.gz` (`sha256: 2f3436b6609cbbb7a7f83a5051855ad320419d5098085e8072d4caae19599862`)
- **Windows (`x64`, static):** `devilutionx-dapi-windows-x64.zip` (`sha256: ffc77c229c23e72c159a36c3c03407048a2ad866f879ad7742d1e1cd5837b4f5`)
- **macOS (Apple Silicon `arm64`, standalone `.app`):** `devilutionx-dapi-macos-arm64.tar.gz` (`sha256: 25caaa89838b21f7a80c5b823e2b429907034432a5e4a70d67bce5c00764ad09`)

Extract the archive (keeping the bundled non-copyrighted `assets/` folder next to `devilutionx` / `devilutionx.exe`, or keeping `devilutionx.app` intact on macOS) and supply your own legally obtained retail `DIABDAT.MPQ`.

On Ubuntu 24.04, install the runtime shared libraries required by the prebuilt Linux binary:

```bash
sudo apt-get update && sudo apt-get install -y \
  libsdl2-2.0-0 libsodium23 libprotobuf-lite32t64 libpng16-16t64 libbz2-1.0
```

On macOS (Apple Silicon), the `.app` bundle is ad-hoc signed with all `.dylib`s bundled inside `Contents/Frameworks/`. Clear Gatekeeper quarantine once after extracting, and pass the inner Mach-O binary to `--engine-binary`:

```bash
xattr -dr com.apple.quarantine devilutionx.app
# Pass this path to dait:
# --engine-binary /path/to/devilutionx.app/Contents/MacOS/devilutionx
```

### Option B: Clone & Build from Source (`NiteKat/devilutionX` PR `#7983`)

```bash
git clone https://github.com/NiteKat/devilutionX.git
cd devilutionX
git checkout dapiintegration  # PR #7983 (commit 7371ff67d55ab8724acffe4ccc17fd087c4f601e)

# Install system build dependencies (Ubuntu 24.04)
sudo apt-get update && sudo apt-get install -y \
  cmake ninja-build g++ libsdl2-dev libsodium-dev libpng-dev \
  libfmt-dev libprotobuf-dev protobuf-compiler libsfml-dev \
  libabsl-dev libbz2-dev gettext

# On commit 7371ff67, update the stale control.h include if compiling against merged master:
sed -i 's|#include "control.h"|#include "control/control.hpp"|' Source/dapi/*.h Source/dapi/*.cpp

cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF -DDAPI_SERVER=ON
cmake --build build -j"$(nproc)"
```

*(Note: Refer to upstream `NiteKat/devilutionX` `CMakeLists.txt` / `vcpkg.json` if building with vcpkg or running under `Xvfb` / headless SDL audio dummy driver `SDL_AUDIODRIVER=dummy`.)*

---

## 2. Locked Official Config (`docker/official_diablo.ini`) & Headless Launch

Copy your legally owned `DIABDAT.MPQ` (lowercase `diabdat.mpq` on Linux) into DevilutionX's data directory (e.g. `~/.local/share/diasurgical/devilution/`).

For Official benchmarks, mount **`docker/official_diablo.ini`** read-only via `--config-dir` with `--diablo` (forcing Diablo 1 mode without Hellfire and disabling QoL alterations such as `Disable Crippling Shrines`, `Auto Gold Pickup`, `Auto Refill Belt`, `adria_refills_mana`, V-Sync, and CPU FPS sleep caps):

```bash
mkdir -p /tmp/dx_config /tmp/dx_save
cp docker/official_diablo.ini /tmp/dx_config/diablo.ini
chmod 0444 /tmp/dx_config/diablo.ini

# Desktop (Linux/Windows): launch with a window so you can click Multiplayer -> New Hero
./build/devilutionx \
  --diablo \
  --data-dir /path/to/mpq \
  --config-dir /tmp/dx_config \
  --save-dir /tmp/dx_save \
  -n
```

*(Tip for **OBS / streaming**: `official_diablo.ini` sets `Upscale=0` (software surface) and muted audio, so OBS Game Capture cannot hook it — use **Window Capture** with **Windows 10 (1903 and up)**, or swap in **`docker/official_diablo_upscale.ini`** (identical except `Upscale=1` and unmuted audio, allowlisted in Protocol `v1`), which enables hardware-accelerated SDL2 rendering for Game Capture, resizable windows, and sound.)*

*(For headless Linux servers without a monitor, launch inside `Xvfb` as shown in Section 4 — see `scripts/dx_quiet.py` for an automated menu-navigation example. Avoid `SDL_VIDEODRIVER=dummy` unless automating input without a window.)*

Start a **Multiplayer** game with a brand-new Level 1 Warrior, Rogue, or Sorcerer on Normal difficulty (`gameMode=1`, `gnDifficulty=0`, `currlevel=0`, empty stash).

---

## 3. Attach the Diablo1Bench Ironman Evaluator Proxy (with Attestation, Accelerated Execution & Watchdogs)

Start `dait proxy` with `--engine-port 0` to auto-discover DevilutionX's DAPI port via UDP port `1024`, attach Rule #11 SHA-256 attestation hashes to the SQLite ledger, configure server-controlled speed (`--server-tps`) or tick striding (`--tick-stride`), and enforce official anti-stall/time/town caps:

```bash
dait proxy \
  --engine-host 127.0.0.1 \
  --engine-port 0 \
  --listen-host 127.0.0.1 \
  --listen-port 1026 \
  --ledger runs/official/ledger.sqlite \
  --out runs/official/runs \
  --agent-id my-ironman-agent \
  --engine-binary /path/to/devilutionx \
  --diabdat-mpq /path/to/mpq/diabdat.mpq \
  --config-ini docker/official_diablo.ini \
  --server-tps 100 \
  --tick-stride 1 \
  --capture-display :99 \
  --capture-format webm \
  --stall-max-seconds 300 \
  --stall-max-ticks 6000 \
  --max-run-wall-seconds 10800 \
  --max-think-time-seconds 1200 \
  --max-town-window-ticks 6000 \
  --mode official
```

> **Note on DevilutionX `--server-tps` cap (`<= 255`):** In upstream DevilutionX (`Source/multi.h`), `sgGameInitInfo.nTickRate` is stored as `uint8_t` (`gnTickDelay = 1000 / nTickRate`). Values above `255` wrap modulo `256`, and `1024` (`0 mod 256`) causes division-by-zero (`SIGFPE`). `dait proxy` validates `--server-tps` in `[1, 255]` (`255` yields `gnTickDelay = 3 ms`) while allowing client `SetFPS >= 20` (clamping values `> 255` to `255`) and blocking `< 20` in Official mode.

Point your C++ or Python `DAPIClient` at `127.0.0.1:1026`. Every frame is validated against Rules #1–#11 (including item provenance, single-session town locks/caps, and cross-difficulty state hashes), sanitized for strict Fog-of-War & unidentified item compliance, profiled (`timing_profile.json`), attested (`attestation.json`), and logged to `telemetry.jsonl`, `death_snapshot.json` (on death), `death_clip.webm` (when `--capture-display` is enabled), `autopsy.html`, and `replay.dait.gz`.

---

## 4. Live `/dev/shm` Death Video Capture & Interactive Leaderboard Viewer

To capture playable `640x480 @ 20 FPS` death clips (`30s` pre-death + `3s` post-death, `< 2 MB`) without touching DevilutionX or buffering uncompressed frames in Python:

1. Run DevilutionX inside a 24-bit virtual Xvfb framebuffer (`Xvfb :99 -screen 0 640x480x24 -nolisten tcp` with `DISPLAY=:99 SDL_AUDIODRIVER=dummy`).
2. Pass `--capture-display :99` (plus optional `--capture-format webm|mp4`, `--capture-segment-time 10`, `--capture-segment-wrap 5`, `--capture-post-death-seconds 3.0`, `--capture-shm-dir /dev/shm/dait_clips`) to `dait proxy`.
3. Export an interactive leaderboard where clicking any **Official Run Death** opens a modal with both the death clip and the pre-death inventory/equipment Morgue Snapshot:

```bash
dait leaderboard --db runs/official/ledger.sqlite --mode official --verify --html runs/official/leaderboard.html --embed-clips
```
