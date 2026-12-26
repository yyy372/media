"""轻量 UI 状态持久化：让刷新页面后已填写的表单/选择不丢失。

数据保存在 storage/ui_state/ui_state.json，只存纯 JSON 可序列化的值。
"""

import json
import os

from app.utils import utils


def _state_file():
    return os.path.join(utils.storage_dir("ui_state"), "ui_state.json")


def load_ui_state():
    try:
        with open(_state_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ui_state(updates):
    if not isinstance(updates, dict) or not updates:
        return
    state = load_ui_state()
    changed = False
    for key, value in updates.items():
        if state.get(key) != value:
            state[key] = value
            changed = True
    if not changed:
        return
    path = _state_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        pass
