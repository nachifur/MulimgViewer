"""Shared translation catalogs. English text is the fallback message ID."""
import json
from functools import lru_cache
from pathlib import Path

from .languages import DEFAULT_LANGUAGE, LANGUAGE_INFO


@lru_cache(maxsize=4)
def catalog(code):
    if code == DEFAULT_LANGUAGE or code not in LANGUAGE_INFO:
        return {}
    path = Path(__file__).with_name("locales") / f"{code}.json"
    return json.loads(path.read_text(encoding="utf-8"))


CANVAS_MENU_LABELS = {
    "refresh": "🔄 refresh",
    "previous": "⬅️ Previous Page",
    "next": "➡️ Next Page",
    "save": "💾 Save",
    "select": "Select image",
    "create": "🔍 Create zoom box here",
    "clear": "🗑️ Clear all zoom boxes",
    "box": "Selection box",
    "move": "Move box {box} to this position",
    "delete": "Delete box {box}",
    "inject": "📝 Inject title: {title}",
    "image": "Image",
}


language = DEFAULT_LANGUAGE


def tr(message):
    return catalog(language).get(message, message)


def set_language(code):
    global language
    selected = code if isinstance(code, str) and code in LANGUAGE_INFO else DEFAULT_LANGUAGE
    changed = selected != language
    language = selected
    return changed
