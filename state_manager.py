import json
from pathlib import Path

STATE_FILE = Path(__file__).with_name("bet_state.json")

DEFAULT_STATE = {
    "level": 1,
    "last_processed_issue": None,
    "last_processed_message_id": 0,
    "stopped": False
}


def load_state():
    if not STATE_FILE.exists():
        save_state(DEFAULT_STATE)
        return DEFAULT_STATE.copy()

    with STATE_FILE.open("r", encoding="utf-8") as file:
        state = json.load(file)

    for key, value in DEFAULT_STATE.items():
        state.setdefault(key, value)

    return state


def save_state(state):
    temp_file = STATE_FILE.with_suffix(".tmp")

    with temp_file.open("w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)

    temp_file.replace(STATE_FILE)
