"""Seed missing public defaults before the Pod volume masks /app/data."""
from pathlib import Path
import shutil
import tempfile


def initialize(source: Path, volume: Path) -> None:
    target = volume / "config"
    if target.is_symlink():
        raise ValueError("config must be a directory on the data volume")
    target.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=volume, prefix=".config-") as staging:
        for name in ("agents", "external_links.json"):
            destination = target / name
            if destination.is_symlink():
                raise ValueError(f"refusing linked config entry: {name}")
            if destination.exists():
                continue
            origin = source / name
            staged = Path(staging) / name
            if name == "agents":
                shutil.copytree(origin, staged)
            elif origin.is_file():
                shutil.copyfile(origin, staged)
            else:
                continue
            staged.rename(destination)


if __name__ == "__main__":
    initialize(Path("/app/data/config"), Path("/volume"))
