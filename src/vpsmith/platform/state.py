import json
from pathlib import Path

from .checks import ModelError
from .files import write_durably
from .model import State

STATE_FILE = "state.json"


class StateError(RuntimeError):
    """Stored state is invalid or unsupported."""


def state_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_FILE


def load_state(data_dir: Path) -> State:
    path = state_path(data_dir)
    if not path.exists():
        raise StateError(f"{path}: project state does not exist")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return State.from_dict(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ModelError) as exc:
        raise StateError(f"{path}: invalid state: {exc}") from exc


def save_state(data_dir: Path, state: State) -> None:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = state_path(data_dir)
    try:
        payload = json.dumps(state.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"
    except ModelError as exc:
        raise StateError(str(exc)) from exc
    write_durably(path, payload.encode("utf-8"))
