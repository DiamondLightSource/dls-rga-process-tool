"""Local device inventory and per-serial operator settings (JSON files)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .model import ScanSettings
from .transport import DEFAULT_PORT

# Oven 2's saved EasyView analogue profile (easyview.cfg.xml, MKS104-J0123245)
# Process Eye uses source settings 5 for Oven 2 (easyview.cfg.xml sourceindex="5")
OVEN2_SETTINGS = ScanSettings(
    first_mass=1,
    last_mass=100,
    accuracy=5,
    points_per_peak=32,
    egain=0,
    source=5,
    detector=3,
)


@dataclass
class Device:
    alias: str
    host: str
    port: int = DEFAULT_PORT
    serial: str = ""

    @property
    def endpoint(self) -> str:
        return f"{self.host}:{self.port}"

    def matches(self, text: str) -> bool:
        t = text.lower().strip()
        return not t or any(
            t in x.lower() for x in (self.alias, self.serial, self.endpoint)
        )


SEED = [Device("Oven 2 RGA", "172.23.242.77", 10014, "MKS104-J0123245")]


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "dls-rga-process-tool"


class Store:
    def __init__(self, directory: Path | None = None) -> None:
        self.dir = directory or config_dir()

    def _load(self, name: str) -> Any:
        try:
            return json.loads((self.dir / name).read_text())
        except (OSError, ValueError):
            return None

    def _save(self, name: str, data: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".{name}.tmp"
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.dir / name)

    def devices(self) -> list[Device]:
        data = self._load("devices.json")
        if not isinstance(data, list):
            return list(SEED)
        return [Device(**d) for d in data]  # type: ignore[arg-type]

    def save_devices(self, devices: list[Device]) -> None:
        self._save("devices.json", [asdict(d) for d in devices])

    def settings(self, serial: str) -> ScanSettings:
        data = self._load("settings.json") or {}
        if serial in data:
            try:
                return ScanSettings.from_dict(data[serial])
            except (TypeError, ValueError):
                pass
        return OVEN2_SETTINGS if serial == SEED[0].serial else ScanSettings()

    def has_settings(self, serial: str) -> bool:
        data = self._load("settings.json") or {}
        return serial in data

    def save_settings(self, serial: str, s: ScanSettings) -> None:
        data = self._load("settings.json") or {}
        data[serial] = s.to_dict()
        self._save("settings.json", data)
