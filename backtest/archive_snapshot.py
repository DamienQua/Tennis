"""Archives datées et adressées par leur contenu pour les simulations historiques."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd


@dataclass(frozen=True)
class ArchiveSnapshot:
    directory: Path
    files: tuple[dict[str, str], ...]

    @classmethod
    def capture(cls, source, output_dir, circuits, through_year: int):
        source = Path(source)
        workbooks = {}
        for circuit in circuits:
            for path in sorted(source.glob(f"{circuit}_[0-9][0-9][0-9][0-9].xlsx")):
                if int(path.stem[-4:]) <= through_year:
                    workbooks[path.name] = path.read_bytes()
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in workbooks.items()}
        key = hashlib.sha256(repr(sorted(hashes.items())).encode()).hexdigest()
        directory = Path(output_dir) / "archives" / key
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for name, data in workbooks.items():
            path = directory / name
            if path.exists():
                if hashlib.sha256(path.read_bytes()).hexdigest() != hashes[name]:
                    raise ValueError(f"Instantané historique modifié : {path}")
                continue
            with NamedTemporaryFile(dir=directory, delete=False) as tmp:
                tmp.write(data)
            os.replace(tmp.name, path)
        return cls(directory, tuple(
            {"archive": name, "sha256": digest, "snapshot": key, "captured_utc": timestamp}
            for name, digest in sorted(hashes.items())
        ))

    def load(self, circuit: str) -> pd.DataFrame:
        frames = []
        for item in self.files:
            path = self.directory / item["archive"]
            if path.name.startswith(f"{circuit}_"):
                frame = pd.read_excel(path)
                frame["archive_season"] = int(path.stem[-4:])
                frames.append(frame)
        if not frames:
            return pd.DataFrame()
        data = pd.concat(frames, ignore_index=True)
        data["Date"] = pd.to_datetime(data["Date"]).dt.normalize()
        return data.sort_values("Date", kind="stable").reset_index(drop=True)
