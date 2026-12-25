import json
from pathlib import Path
from typing import Optional

from quickquip.common.fs_durability import durable_write


def save_json(path: str | Path, data: dict) -> None:
    path = Path(path)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    durable_write(path, payload)


def load_json(path: str | Path) -> Optional[dict]:
    path = Path(path)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
