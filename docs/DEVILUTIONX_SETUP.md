# Live DevilutionX + DAPI Setup Guide

`Diablo1Bench` contains **zero copyrighted Diablo 1 game assets**. To run live full-game evaluations (all 48 levels across Normal, Nightmare, and Hell) against the real **DevilutionX** engine, build DevilutionX with upstream DAPI PR `#7983` and supply your own legally obtained `DIABDAT.MPQ` (e.g. from GOG.com).

---

## 1. Clone & Build DevilutionX with DAPI (`NiteKat/devilutionX` PR `#7983`)

```bash
git clone https://github.com/NiteKat/devilutionX.git
cd devilutionX
git checkout dapiintegration  # PR #7983 (commit 7371ff67d55ab8724acffe4ccc17fd087c4f601e)

# Install system build dependencies (Ubuntu 24.04)
sudo apt-get update && sudo apt-get install -y \
  cmake ninja-build g++ libsdl2-dev libsodium-dev libpng-dev \
  libfmt-dev libprotobuf-dev protobuf-compiler libsfml-dev

cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build -j"$(nproc)"
```

*(Note: Refer to upstream `NiteKat/devilutionX` `CMakeLists.txt` / `vcpkg.json` if building with vcpkg or headless SDL video dummy driver `SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy`.)*

---

## 2. Place `DIABDAT.MPQ` & Launch Headless Multiplayer

Copy your legally owned `DIABDAT.MPQ` (lowercase `diabdat.mpq` on Linux) into DevilutionX's data directory (e.g. `~/.local/share/diasurgical/devilution/` or alongside `devilutionx`):

```bash
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ./build/devilutionx --data-dir /path/to/mpq
```

Start a **Multiplayer** game with a brand-new Level 1 Warrior, Rogue, or Sorcerer on Normal difficulty (`gameMode=1`, `gnDifficulty=0`, `currlevel=0`, empty stash).

---

## 3. Attach the DAIT Ironman Evaluator Proxy

Start `dait proxy` pointing either at DevilutionX's TCP port (or `--engine-port 0` to auto-discover via DAPI UDP broadcast on port `1024`):

```bash
dait proxy \
  --engine-host 127.0.0.1 \
  --engine-port 1025 \
  --listen-host 127.0.0.1 \
  --listen-port 1026 \
  --ledger runs/official/ledger.sqlite \
  --out runs/official/runs \
  --agent-id my-ironman-agent \
  --mode official
```

Point your C++ or Python `DAPIClient` at `127.0.0.1:1026`. Every frame will be validated against Rules #1-#11, sanitized for strict Fog-of-War compliance, and logged to `telemetry.jsonl` + `autopsy.html`.
