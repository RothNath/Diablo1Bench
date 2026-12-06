"""Rule #11 Runtime Configuration & Binary/MPQ Attestation Helpers."""

from __future__ import annotations

import configparser
import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, Field

OFFICIAL_DIABLO_INI_REQUIRED_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("Mods", "adria_refills_mana", "0"),
    ("Mods", "hf", "0"),
    ("GameMode", "Game", "2"),
    ("GameMode", "Shareware", "0"),
    ("Graphics", "Frame Rate Control", "0"),
    ("Game", "Disable Crippling Shrines", "0"),
    ("Game", "Auto Gold Pickup", "0"),
    ("Game", "Auto Refill Belt", "0"),
    ("Game", "Auto Elixir Pickup", "0"),
    ("Game", "Auto Oil Pickup", "0"),
    ("Game", "Auto Pickup in Town", "0"),
    ("Game", "Auto Equip Weapons", "0"),
    ("Game", "Auto Equip Armor", "0"),
    ("Game", "Auto Equip Helms", "0"),
    ("Game", "Auto Equip Shields", "0"),
    ("Game", "Auto Equip Jewelry", "0"),
    ("Game", "Heal Potion Pickup", "0"),
    ("Game", "Full Heal Potion Pickup", "0"),
    ("Game", "Mana Potion Pickup", "0"),
    ("Game", "Full Mana Potion Pickup", "0"),
    ("Game", "Rejuvenation Potion Pickup", "0"),
    ("Game", "Full Rejuvenation Potion Pickup", "0"),
    ("Game", "Run in Town", "0"),
    ("Game", "MultiplayerFullQuests", "0"),
    ("Game", "Theo Quest", "0"),
    ("Game", "Cow Quest", "0"),
    ("Game", "Quick Cast", "0"),
    ("Game", "Pause Game When Window Loses Focus", "0"),
)


class RuntimeAttestation(BaseModel):
    """Cryptographic attestation record for DevilutionX binary, DIABDAT.MPQ, and diablo.ini."""

    engine_binary_path: str = ""
    engine_binary_sha256: str = ""
    diabdat_mpq_path: str = ""
    diabdat_mpq_sha256: str = ""
    config_ini_path: str = ""
    config_ini_sha256: str = ""
    official_config_valid: bool | None = None
    config_validation_errors: list[str] = Field(default_factory=list)
    server_tps: int | None = None
    tick_stride: int = 1
    attestation_sha256: str = ""


def sha256_path(path: str | Path) -> str:
    """Compute hex SHA-256 of an existing file."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Attestation file does not exist: {p}")
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_official_diablo_ini(ini_path: str | Path) -> tuple[bool, list[str]]:
    """Verify `diablo.ini` satisfies all Rule #11 vanilla Diablo 1 Ironman invariants."""
    p = Path(ini_path)
    if not p.exists() or not p.is_file():
        return False, [f"diablo.ini does not exist: {p}"]

    parser = configparser.RawConfigParser(strict=False)
    parser.optionxform = lambda opt: opt  # preserve exact DevilutionX INI key casing
    parser.read(p, encoding="utf-8")

    errors: list[str] = []
    for section, key, expected in OFFICIAL_DIABLO_INI_REQUIRED_SETTINGS:
        if not parser.has_section(section):
            errors.append(f"Missing section [{section}] (required {key}={expected})")
            continue
        if not parser.has_option(section, key):
            errors.append(f"Missing [{section}] {key} (expected {expected})")
            continue
        actual = parser.get(section, key).strip()
        if actual != expected:
            errors.append(f"[{section}] {key}={actual!r} (expected {expected!r})")

    # Validate [Game] Speed fits DevilutionX uint8_t sgGameInitInfo.nTickRate (20..255)
    if not parser.has_section("Game") or not parser.has_option("Game", "Speed"):
        errors.append("Missing [Game] Speed (expected integer in 20..255)")
    else:
        raw_speed = parser.get("Game", "Speed").strip()
        try:
            speed_val = int(raw_speed)
        except ValueError:
            errors.append(f"[Game] Speed={raw_speed!r} is not a valid integer")
        else:
            if speed_val < 20 or speed_val > 255:
                errors.append(
                    f"[Game] Speed={speed_val} outside safe uint8_t nTickRate range [20, 255] "
                    "(values > 255 wrap mod 256 and 1024 triggers SIGFPE in 1000 / nTickRate)"
                )

    return (len(errors) == 0, errors)


def build_runtime_attestation(
    *,
    engine_binary_path: str | Path | None = None,
    diabdat_mpq_path: str | Path | None = None,
    config_ini_path: str | Path | None = None,
    server_tps: int | None = None,
    tick_stride: int = 1,
) -> RuntimeAttestation:
    """Hash engine artifacts, validate `diablo.ini`, and compute composite `attestation_sha256`."""
    bin_path_str = ""
    bin_sha = ""
    if engine_binary_path is not None:
        bin_p = Path(engine_binary_path)
        bin_sha = sha256_path(bin_p)
        bin_path_str = str(bin_p)

    mpq_path_str = ""
    mpq_sha = ""
    if diabdat_mpq_path is not None:
        mpq_p = Path(diabdat_mpq_path)
        mpq_sha = sha256_path(mpq_p)
        mpq_path_str = str(mpq_p)

    cfg_path_str = ""
    cfg_sha = ""
    cfg_valid: bool | None = None
    cfg_errors: list[str] = []
    if config_ini_path is not None:
        cfg_p = Path(config_ini_path)
        cfg_sha = sha256_path(cfg_p)
        cfg_path_str = str(cfg_p)
        cfg_valid, cfg_errors = validate_official_diablo_ini(cfg_p)

    att_sha = ""
    if bin_sha or mpq_sha or cfg_sha:
        payload = {
            "config_ini_sha256": cfg_sha,
            "diabdat_mpq_sha256": mpq_sha,
            "engine_binary_sha256": bin_sha,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        att_sha = hashlib.sha256(encoded).hexdigest()

    return RuntimeAttestation(
        engine_binary_path=bin_path_str,
        engine_binary_sha256=bin_sha,
        diabdat_mpq_path=mpq_path_str,
        diabdat_mpq_sha256=mpq_sha,
        config_ini_path=cfg_path_str,
        config_ini_sha256=cfg_sha,
        official_config_valid=cfg_valid,
        config_validation_errors=cfg_errors,
        server_tps=server_tps,
        tick_stride=int(tick_stride),
        attestation_sha256=att_sha,
    )
