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
    "refresh": "Refresh",
    "previous": "Previous Page",
    "next": "Next Page",
    "save": "Save",
    "select": "Select image",
    "create": "Create zoom box here",
    "clear": "Clear all zoom boxes",
    "box": "Selection box",
    "move": "Move box {box} to this position",
    "delete": "Delete box {box}",
    "inject": "Inject title: {title}",
    "image": "Image",
}


language = DEFAULT_LANGUAGE


def unlabelled_control_names(translate):
    """Give controls without an adjacent caption the same spoken names in both clients."""
    names = {
        'choice_input_mode': translate('Input mode'),
        'output_directory': translate('Output folder'),
        'customfunc_choice': translate('Algorithm'),
        'title_rename_text': translate('Rename'),
    }
    for field, row in (
        ('func_layout_vertical', 'Algorithms'), ('img_vertical', 'Page'),
        ('one_img_vertical', 'Per source'), ('img_unit_vertical', 'Image unit'),
        ('magnifer_vertical', 'Magnifiers'),
    ):
        names[field] = f'{translate(row)} · {translate("Vertical")}'
    return names


def tr(message):
    return catalog(language).get(message, message)


def set_language(code):
    global language
    selected = code if isinstance(code, str) and code in LANGUAGE_INFO else DEFAULT_LANGUAGE
    changed = selected != language
    language = selected
    return changed
