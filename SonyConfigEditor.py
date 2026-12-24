"""Sony Config Editor - reads, converts and writes Sony Cinecam configuration files.

Currently supported: PXW-FS7 / PXW-FS7M2 SCENE files (*.SCENE), ALL files (*.ALL) and user menu files (*.USER: the 20 slots of the camera's user menu can be edited,
moved and saved; the camera accepts only the file of its own model).

Requirements: Python 3.10 or newer with Tkinter (Windows/macOS: included in the python.org installer;
Debian/Ubuntu: sudo apt install python3-tk; Fedora: sudo dnf install python3-tkinter) and one extra library:

    pip install customtkinter

Only to build an executable (see build_exe.bat for Windows, build_app.sh for Linux/macOS):

    pip install pyinstaller
"""

import argparse
import collections
import colorsys
import contextlib
import functools
import hashlib
import locale
import math
import os
import queue
import re
import json
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
from customtkinter.windows.widgets.appearance_mode import AppearanceModeTracker

_version = "0.9.2"
_date = "2026-12-24"

APP_NAME = "Sony Config Editor"
CONTACT_EMAIL = "sonyconfigeditor@gmail.com"
THANKS_LINKS = ["https://vortexmedia.com/", "https://vortexmedia.com/field-guide-books.html"]      # sample set A (Doug the author of sample set A), agreed 2026-10-22
SCENE_MAGIC = "V01.00^^^^^^^^^"
SCENE_NAME_WIDTH = 17  # name field incl. '^' padding
SCENE_FOOTER = "%%%%"
CHANGED_COLOR = "#f0ad4e"
WARNING_COLOR = "#e57373"
# main menus of the camera = the tabs of the parameter table (in the order of the camera's menu); a parameter belongs to the tab of the first part of its
# "subgroup" in the databases ("Paint › Gamma" -> Paint); parameters without a database entry and the sub-group "Other" are in Unknown.
# Icons are Unicode symbols (no image files). Video, TC/UB and Media follow as soon as parameters of those menus are decoded.
MENUS = [("system", "System", "⚙"), ("camera", "Camera", "📹"), ("paint", "Paint", "🎨"), ("audio", "Audio", "🔊"), ("video", "Video", "🖥"), ("vf", "VF", "👁"), ("tcub", "TC/UB", "⏱"),
         ("recording", "Recording", "⏺"), ("media", "Media", "💾"), ("file", "File", "📁"), ("user", "User", "👤"), ("unknown", "Unknown", "❓")]
GROUPS = [(key, title) for key, title, _icon in MENUS]
GROUP_ICONS = {key: icon for key, _title, icon in MENUS}
MENU_OF_PREFIX = {title: key for key, title, _icon in MENUS if key != "unknown"}
DEFAULT_COLLAPSED = {"unknown"}
# order of the camera-menu sub-groups inside a menu (parameters get "subgroup" in the databases; others: "Other"); Paint as in the camera: White first
SUBGROUP_ORDER = [
    "System › Country", "System › Base Setting", "System › Codec / Rec Format", "System › Rec Format (companion values)", "System › Assignable Button", "System › Assignable Dial", "System › Rec Lamp", "System › Fan Control", "System › ND Dial", "System › HOLD Switch Setting", "System › Lens", "System › Language", "System › Clock Set", "System › GPS", "System › IR Remote", "System › Camera Battery Alarm", "System › Camera DC IN Alarm", "System › Ext. Unit Battery Alarm", "System › Ext. Unit DC IN Alarm", "System › Camera Config",
    "Camera › ISO/Gain/EI", "Camera › ND Filter", "Camera › Auto Exposure", "Camera › Focus", "Camera › Shutter", "Camera › Color Bars", "Camera › Noise Suppression", "Camera › Flicker Reduce", "Camera › SteadyShot", "Camera › Handle Zoom", "Camera › Video Light Set",
    "Paint › White", "Paint › Offset White", "Paint › Black", "Paint › Gamma", "Paint › Black Gamma", "Paint › Knee / White Clip", "Paint › White Clip", "Paint › Detail", "Paint › Skin Detail", "Paint › Detail / Aperture", "Paint › Matrix", "Paint › Maintenance",
    "Recording › S&Q Motion", "Recording › Interval Rec", "Recording › Simul Rec", "Recording › SDI/HDMI Rec Control", "Media › Clip", "Audio › Input", "Audio › Output", "Video › Output", "Video › Output Setting", "Video › Output Display", "Video › Monitor LUT", "VF › Marker", "VF › VF Setting", "VF › Zebra", "VF › Peaking", "TC/UB › Timecode", "TC/UB › TC Display", "TC/UB › Users Bit", "TC/UB › HDMI TC Out", "File › Clip", "File › Scene File", "User › Menu",
]
REORDER_BY_LOCK = {"Camera › ISO/Gain/EI"}      # sub-groups whose usable rows move to the top, the greyed-out ones follow below a divider line
CATEGORIES = ()      # the menus are tabs now; a heading per menu inside a tab would only repeat the tab name (the mechanism for headings is kept)


def menu_of(info: dict | None) -> str:
    """The tab (main menu) of a parameter."""
    if not info:
        return "unknown"
    return MENU_OF_PREFIX.get(info.get("subgroup", "Other").split(" › ")[0], "unknown")


FILTER_DELAY_MS = 150
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))  # _MEIPASS: bundled by PyInstaller
# SCENE, ALL and USER files share the container format but use different parameter IDs -> one database per file type
PARAM_DB_FILES = {"scene": BASE_DIR / "scene_parameters.json", "all": BASE_DIR / "all_parameters.json", "user": BASE_DIR / "user_parameters.json"}
USER_MENU_FILE = BASE_DIR / "user_menu_items.json"      # names of the menu item numbers of the user menu (.USER files)
NO_NAME = ""      # content of the file name field of the open dialog while no file is marked
USER_SLOTS = 20      # slots of the user menu (IDs 00001 to 00020)
USER_PREVIEW_SLOTS = 6      # the file dialog shows the first six
USER_MENU_BASE = 0x06000000      # a slot of the user menu holds this value plus the number of the menu item (0 = empty slot)
PARAM_DB_FILE = PARAM_DB_FILES["scene"]
TEMPLATE_DIR = BASE_DIR / "templates"
DEFAULTS_FILE = BASE_DIR / "defaults.json"   # neutral values for "Neu" (documented defaults of the manual, no factory dump)
ID_MAP_FILE = BASE_DIR / "id_map.json"   # SCENE id -> ALL id per model, for switching between the two file types
MODELS = ("PXW-FS7", "PXW-FS7M2")
# Supported file types by extension.
FILE_TYPES = {".scene": "Sony SCENE File", ".all": "Sony ALL File", ".user": "Sony USER Menu File"}
KIND_OF_EXT = {".scene": "scene", ".all": "all", ".user": "user"}
EXT_OF_KIND = {kind: ext.upper() for ext, kind in KIND_OF_EXT.items()}
# ALL files use the same container (MD5 line, V01.00, name, model, ID=value, %%%%) as SCENE files
LOADERS = {".scene": lambda path: SceneFile.load(path), ".all": lambda path: SceneFile.load(path), ".user": lambda path: SceneFile.load(path)}
HISTORY_LIMIT = 200
COALESCE_SECONDS = 1.0  # consecutive edits of the same field within this time form one undo step


PARAM_DB_ERRORS: dict[str, str] = {}   # kind -> reason, while a parameter database could not be read (shown to the user)


def _read_param_file(kind: str) -> dict:
    """Read a parameter database. A file that is just being written is retried; a real failure is remembered, never silent."""
    error = ""
    for _attempt in range(6):
        try:
            data = json.loads(PARAM_DB_FILES[kind].read_text(encoding="utf-8"))
            PARAM_DB_ERRORS.pop(kind, None)
            return data
        except (OSError, ValueError) as exc:
            error = f"{PARAM_DB_FILES[kind].name}: {exc}"
            time.sleep(0.25)
    PARAM_DB_ERRORS[kind] = error
    return {}


def load_param_db(kind: str = "scene") -> dict:
    return translate_db({k: v for k, v in _read_param_file(kind).items() if not k.startswith("_")})


_USER_MENU_CACHE: dict = {"stamp": None, "data": {}}


def _user_menu_data() -> dict:
    """The parsed user_menu_items.json (read again when the file changes: the table of a user menu asks for it once per slot and refresh).
    Raises OSError / ValueError like reading it directly."""
    stat = USER_MENU_FILE.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    if _USER_MENU_CACHE["stamp"] != stamp:
        _USER_MENU_CACHE["data"] = json.loads(USER_MENU_FILE.read_text(encoding="utf-8"))
        _USER_MENU_CACHE["stamp"] = stamp
    return _USER_MENU_CACHE["data"]


def load_user_menu_names() -> dict:
    """Menu item number (str) -> name of the items of the user menu that are known (user_menu_items.json), empty if the file is missing."""
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return {}
    return {str(number): entry["name"] for number, entry in items.items() if isinstance(entry, dict) and entry.get("name")}


def load_user_menu_flags() -> dict:
    """Menu item number -> IDs of the flags (sub-elements of the item that are switched on) of the items whose flags are known."""
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return {}
    return {int(number): list(entry["flags"]) for number, entry in items.items() if isinstance(entry, dict) and isinstance(entry.get("flags"), list)}      # an empty list = known: the item has no sub-elements


def load_user_menu_subs() -> dict:
    """Menu item number -> (names of its sub-elements, IDs of their flags in the same order) for the items where both are known. 'sub_flags' are the flags of the
    sub-elements; 'flags' (all flags that come on with the item) can hold more (Focus: twelve flags that no sub-element switches)."""
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return {}
    return {int(number): (list(entry["sub_elements"]), list(entry.get("sub_flags", entry.get("flags", [])))) for number, entry in items.items()
            if isinstance(entry, dict) and entry.get("sub_elements") and len(entry.get("sub_flags", entry.get("flags", []))) == len(entry["sub_elements"])}


def user_menu_not_on(model: str | None) -> set:
    """Numbers of the menu items the camera model does not offer (``not_on_models`` in user_menu_items.json: the FS7 has no ND Filter item)."""
    if not model:
        return set()
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return set()
    return {int(number) for number, entry in items.items() if isinstance(entry, dict) and model in entry.get("not_on_models", [])}


def user_menu_missing_flags(model: str | None) -> set:
    """IDs of the flags a user menu file of the camera model does not have (an FS7 file lacks 16 of the FS7M2 flags: ``_models`` in user_menu_items.json)."""
    try:
        data = _user_menu_data().get("_models", {})
    except (OSError, ValueError):
        return set()
    return set((data.get(model) or {}).get("missing_flags", []))


def empty_user_params(model: str) -> dict | None:
    """A user menu without any item: 20 empty slots and every flag of the model off (the flag IDs of the FS7M2 file, without the ones the model lacks).
    None for a model that has no user menu here."""
    if model not in MODELS:
        return None
    try:
        keys = [k for k in template_params(TEMPLATE_DIR / "PXW-FS7M2.USER") if k > f"{USER_SLOTS:05d}"]
    except (OSError, SceneFileError):
        return None
    params = {f"{slot:05d}": "0,0" for slot in range(1, USER_SLOTS + 1)}
    missing = user_menu_missing_flags(model)
    params.update({k: "0" for k in keys if k not in missing})
    return params


def load_user_menu_help() -> dict:
    """Menu item number -> one sentence that says what the item is (``help`` in user_menu_items.json), in the active language."""
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return {}
    return {int(number): tr(entry["help"]) for number, entry in items.items() if isinstance(entry, dict) and isinstance(entry.get("help"), str)}


def user_menu_choices(values, model: str | None = None) -> dict:
    """Choices of a user menu slot (raw first value -> text): empty, the known menu items by name (without the ones the camera ``model`` does not offer,
    unless the file holds them), then the numbers that occur in the given slot values (``code,sub`` texts) and have no name yet."""
    names = load_user_menu_names()
    values = list(values)
    used = {int(v.split(",")[0]) - USER_MENU_BASE for v in values if v.split(",")[0].strip().isdigit()}
    missing = user_menu_not_on(model) - used
    choices = {"0": tr("(empty)")}
    for number, name in sorted(names.items(), key=lambda kv: kv[1].lower()):
        if int(number) not in missing:
            choices[str(USER_MENU_BASE + int(number))] = name
    unknown = set()
    for value in values:
        code = value.split(",")[0].strip()
        if code.lstrip("-").isdigit() and code not in choices and int(code) - USER_MENU_BASE >= 0:
            unknown.add(int(code) - USER_MENU_BASE)
    for number in sorted(unknown):
        choices[str(USER_MENU_BASE + number)] = tr("Menu item {number} (name not known yet)").format(number=number)
    return choices


def user_menu_slot_sub(number: int) -> str | None:
    """The second value of a slot (``code,sub``) for a menu item, as the camera writes it: -1 for an item without sub-elements, 0 for one with sub-elements
    (every item checked so far; Codec has 0 in an FS7M2 file although it has none: ``slot_sub`` in the item overrides). None while we do not know the item's
    sub-elements: the value of the slot stays as it is."""
    try:
        entry = _user_menu_data().get("items", {}).get(str(number))
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    if entry.get("slot_sub") is not None:
        return str(entry["slot_sub"])
    if entry.get("sub_elements"):
        return "0"
    if entry.get("flags") == []:
        return "-1"
    return None


def user_flag_owners() -> dict:
    """Flag ID -> (name of the menu item, name of the sub-element or '') for the flags of the user menu that are known."""
    try:
        items = _user_menu_data().get("items", {})
    except (OSError, ValueError):
        return {}
    owners = {}
    for entry in items.values():
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        subs, flags = entry.get("sub_elements") or [], entry.get("flags") or []
        own = entry.get("sub_flags", flags)
        for flag in flags:
            owners.setdefault(flag, (entry["name"], ""))
        if subs and len(own) == len(subs):
            for sub, flag in zip(subs, own):
                owners[flag] = (entry["name"], sub)
    return owners


def user_menu_items_of(params: dict) -> list[dict]:
    """The filled slots of a user menu file: {"slot", "number", "name", "raw"} in slot order (name = the known name or 'ID number')."""
    names = load_user_menu_names()
    out = []
    for slot in range(1, USER_SLOTS + 1):
        raw = params.get(f"{slot:05d}", "")
        code = raw.split(",")[0].strip()
        if code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE:
            number = int(code) - USER_MENU_BASE
            out.append({"slot": slot, "number": number, "name": names.get(str(number)) or tr("ID {number}").format(number=number), "raw": raw})
    return out


def plan_user_import(src_params: dict, dst_params: dict, chosen: list[dict], mode: str) -> tuple[dict, dict]:
    """Values that bring the chosen menu items of one user menu file into another. ``mode`` 'same': each item goes to its own slot (a slot that is
    filled is replaced); 'append': the items go behind the last filled slot, in their order, as far as the 20 slots reach. The flags of the sub-elements of an
    item with known flags come along with the values of the source (so its sub-element selection is taken over).
    The camera fills the user menu from the first slot on without gaps (every file we know is like that): a result with a gap that was not there before
    is reported in ``report["gap"]`` (the empty slots in front of the last filled one) and must not be written.
    A menu item can be in the user menu only once (confirmed on the camera): an item that is in the menu already is left out (``report["skipped"]``).
    Returns (values by ID, report {"placed", "replaced", "dropped", "no_flags", "gap", "skipped"})."""
    flags = load_user_menu_flags()
    values: dict[str, str] = {}
    report = {"placed": 0, "replaced": 0, "dropped": 0, "no_flags": 0, "gap": [], "skipped": 0}
    present = user_menu_items_of(dst_params)
    filled = [i["slot"] for i in present]
    in_menu = {i["number"] for i in present}
    placed_slots = set(filled)
    next_slot = (max(filled) if filled else 0) + 1
    for item in chosen:
        if item["number"] in in_menu:
            report["skipped"] += 1
            continue
        if mode == "same":
            slot = item["slot"]
            if slot in filled:
                report["replaced"] += 1
        else:
            slot = next_slot
            if slot > USER_SLOTS:
                report["dropped"] += 1
                continue
            next_slot += 1
        values[f"{slot:05d}"] = item["raw"]
        placed_slots.add(slot)
        report["placed"] += 1
        if item["number"] in flags:
            for flag in flags[item["number"]]:
                if flag in src_params:
                    values[flag] = src_params[flag]
        else:
            report["no_flags"] += 1
    was_gapless = set(filled) == set(range(1, len(filled) + 1))
    if was_gapless and placed_slots != set(range(1, len(placed_slots) + 1)):
        report["gap"] = [s for s in range(1, max(placed_slots) + 1) if s not in placed_slots]
    return values, report


def slot_ranges(slots: list) -> str:
    """'7-12, 15' for a list of slot numbers."""
    parts, start, previous = [], None, None
    for slot in sorted(slots) + [None]:
        if start is None:
            start = previous = slot
        elif slot is not None and slot == previous + 1:
            previous = slot
        else:
            parts.append(str(start) if start == previous else f"{start}-{previous}")
            start = previous = slot
    return ", ".join(parts)


def load_param_locks(kind: str) -> list:
    """Sub-groups that are greyed out while a condition holds (see _locks in the database)."""
    return translate_db(_read_param_file(kind).get("_locks", []))


def param_db_models(kind: str) -> list | None:
    """Models a parameter database was derived for (None = no restriction)."""
    return _read_param_file(kind).get("_models")


_TEMPLATE_CACHE: dict = {}


def template_params(path: Path) -> dict:
    """Parameters of a template file (a copy). Read again only when the file changes: the header asks for the templates after every edit.
    Raises OSError / SceneFileError like loading it."""
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _TEMPLATE_CACHE.get(path)
    if cached is None or cached[0] != stamp:
        cached = _TEMPLATE_CACHE[path] = (stamp, SceneFile.load(path).params)
    return dict(cached[1])


FACTORY_DIR = TEMPLATE_DIR / "factory"      # the camera's own factory state (SCENE + ALL file after a full reset): what "New" starts from


def factory_params(model: str, kind: str) -> dict | None:
    """Parameters of the factory state of a model (kind "scene" or "all"), None if there is no factory file for it."""
    try:
        return dict(SceneFile.load(FACTORY_DIR / f"{model}.{kind.upper()}").params)
    except (OSError, SceneFileError):
        return None


def new_scene_params(model: str) -> dict | None:
    """Parameters of a new SCENE file: the factory state of the model if there is one, otherwise the model's template plus the neutral values
    of defaults.json (None without template)."""
    factory = factory_params(model, "scene")
    if factory is not None:
        return factory
    params = SceneSession._template(model, "scene")
    if params is None:
        return None
    params = dict(params)
    try:
        neutral = json.loads(DEFAULTS_FILE.read_text(encoding="utf-8")).get("scene", {})
    except (OSError, ValueError):
        neutral = {}
    for pid, how in neutral.items():
        if pid.startswith("_") or pid not in params:
            continue
        parts = params[pid].split(",")
        if how == "zeros":
            params[pid] = ",".join("0" for _ in parts)
        elif how == "zeros_keep_first":
            params[pid] = ",".join([parts[0]] + ["0"] * (len(parts) - 1))
        else:
            params[pid] = how
    return params


SETTINGS_NAME = "settings.json"
MAX_SETTINGS_BYTES = 16 * 1024
SOURCE_LANGUAGE = "en"      # the English texts in the code are the keys of the catalogs in translations/<code>.json
LANG = SOURCE_LANGUAGE      # active language
TRANSLATIONS: dict[str, dict[str, str]] = {}
DEFAULT_LANGUAGE = SOURCE_LANGUAGE      # used when neither a saved choice nor the operating-system language has a catalog
USE_SAVED_LANGUAGE = True   # the tests switch it off and run in the source language
DEFER_TABS = True           # build the rows of the menus that are not shown later (the tests build everything at once)
ROW_CHUNK = 12              # rows that a menu is built with in one step of the background build (the window stays usable between the steps)


def load_translations() -> None:
    TRANSLATIONS.clear()
    folder = BASE_DIR / "translations"
    for path in sorted(folder.glob("*.json")):
        try:
            TRANSLATIONS[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass


def available_languages() -> dict[str, str]:
    """{code: name} of English (source) and every catalog in translations/."""
    names = {SOURCE_LANGUAGE: "English"}
    for code, catalog in TRANSLATIONS.items():
        names[code] = catalog.get("_name", code)
    return names


def tr(text: str) -> str:
    """Text in the active language (unknown texts and the source language stay as they are)."""
    if LANG == SOURCE_LANGUAGE or not text:
        return text
    return TRANSLATIONS.get(LANG, {}).get(text, text)


def tr_all(text: str) -> list[str]:
    """The text in every language (to size widgets for the longest one)."""
    return [text] + [catalog.get(text, text) for catalog in TRANSLATIONS.values()]


_LAZY = {"depth": 0, "real": None}


@contextlib.contextmanager
def lazy_layout():
    """Within the block, update_idletasks does nothing. Every customtkinter widget calls it when it redraws, and it flushes ALL pending
    layout work of the window: with ~1000 rows each configure() would lay out the whole table. The layout happens once, when Tk is idle
    (or at the next explicit update). Can be nested."""
    if _LAZY["depth"] == 0:
        _LAZY["real"] = tk.Misc.update_idletasks
        tk.Misc.update_idletasks = lambda _self: None
    _LAZY["depth"] += 1
    try:
        yield
    finally:
        _LAZY["depth"] -= 1
        if _LAZY["depth"] == 0:
            tk.Misc.update_idletasks = _LAZY["real"]


def lazy(method):
    """Decorator: run a method that changes many widgets with lazy_layout()."""
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        with lazy_layout():
            return method(*args, **kwargs)
    return wrapper


def quiet_scrollbar(scrollbar) -> None:
    """customtkinter's scrollbar flushes ALL pending layout work (canvas.update_idletasks) at every redraw, and Tk redraws it at
    every change of the scroll region: with ~1000 rows that is a full layout of the window per change. Draw without the flush;
    the layout still happens, once, when Tk is idle."""
    original = scrollbar._draw

    def draw(no_color_updates=False):
        canvas = scrollbar._canvas
        canvas.update_idletasks = lambda: None       # instance attribute shadows the method for the duration of the draw
        try:
            original(no_color_updates)
        finally:
            del canvas.update_idletasks

    scrollbar._draw = draw


LONG_LIST = 15            # dropdowns with more entries open a popup with a scrollable list
LONG_LIST_ROWS = 16       # visible rows of that popup
POPUPS_INVISIBLE = False  # set by the tests: no visible window, no grab, no focus


class ListPopup(tk.Toplevel):
    """Scrollable replacement for the dropdown of a long list. The native menu of Windows only scrolls with its arrows (Tk does not hand the mouse
    wheel to it); this list scrolls with the wheel, the arrow keys and Page Up/Down, Enter or a click picks, Esc or a click outside closes.
    It reads the entries (text, disabled or not) from the dropdown menu of the option menu, so locked entries stay locked."""

    def __init__(self, option_menu, invisible: bool = False):
        super().__init__(option_menu.winfo_toplevel())      # a child of the window, not of the option menu: a rebuilt row must not take the list with it
        self.withdraw()           # placed first, shown afterwards (no flash in the corner of the screen)
        self.option_menu, self.dropdown = option_menu, option_menu._dropdown_menu
        self.invisible = invisible
        self.overrideredirect(True)
        if invisible:
            self.attributes("-alpha", 0)
        dropdown = self.dropdown
        fg, bg, hover = dropdown.cget("fg"), dropdown.cget("bg"), dropdown.cget("activebackground")
        self.configure(background="#808080")
        count = len(dropdown._values)
        self.texts = [dropdown.entrycget(i, "label").strip() for i in range(count)]
        self.enabled = [dropdown.entrycget(i, "state") != "disabled" for i in range(count)]
        body = tk.Frame(self, bg=bg)
        body.pack(fill="both", expand=True, padx=1, pady=1)
        font = self._font = tkfont.Font(root=self, font=dropdown._apply_font_scaling(dropdown._font))      # the scaled font of the dropdown (high DPI)
        zero = max(1, font.measure("0"))
        chars = -(-max(font.measure("  " + text) for text in self.texts) // zero) + 2       # as wide as the longest text needs, not as the number of letters
        self.listbox = tk.Listbox(body, height=min(count, LONG_LIST_ROWS), width=chars, activestyle="none", exportselection=False,
                                  selectmode="browse", bg=bg, fg=fg, selectbackground=hover, selectforeground=fg, highlightthickness=0, borderwidth=0,
                                  font=font, cursor="hand2")
        scroll = ctk.CTkScrollbar(body, command=self.listbox.yview, width=14)
        self.listbox.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.listbox.pack(side="left", fill="both", expand=True)
        for i, text in enumerate(self.texts):
            self.listbox.insert("end", "  " + text)
            if not self.enabled[i]:
                self.listbox.itemconfigure(i, fg="#8a8a8a")
        current = option_menu.get()
        values = list(dropdown._values)
        start = values.index(current) if current in values else 0
        self.listbox.selection_set(start)
        self.listbox.activate(start)
        self.listbox.see(start)
        self._place()
        self.bind("<Button-1>", self._press)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.listbox.bind("<Return>", lambda _e: self._pick(self.listbox.index("active")))
        self.listbox.bind("<Motion>", self._hover)
        self.deiconify()
        if not invisible:
            self.after(50, self._take_input)      # not inside the click that opened the list (like the dialogs)

    def _take_input(self):
        """A click anywhere else only closes the list; the keys go to the list."""
        if not self.winfo_exists():
            return
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.listbox.focus_force()

    def _place(self):
        """Below the option menu, above it (or shifted up) when the list would leave the screen; at least as wide as the option menu."""
        self.update_idletasks()      # (the window is withdrawn: sizes are known, nothing is drawn)
        anchor = self.option_menu
        width, height = max(self.winfo_reqwidth(), anchor.winfo_width()), self.winfo_reqheight()
        x, y = anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height()
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        if y + height > screen_h:
            above = anchor.winfo_rooty() - height
            y = above if above >= 0 else max(0, screen_h - height)
        x = max(0, min(x, screen_w - width))
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _row_at(self, y_root: int) -> int:
        return self.listbox.nearest(y_root - self.listbox.winfo_rooty())

    def _hover(self, event):
        row = self.listbox.nearest(event.y)
        if self.enabled[row]:
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(row)
            self.listbox.activate(row)

    def _press(self, event):
        left, top = self.winfo_rootx(), self.winfo_rooty()
        if not (left <= event.x_root < left + self.winfo_width() and top <= event.y_root < top + self.winfo_height()):
            self.destroy()
            return "break"
        if event.widget is self.listbox:
            self._pick(self._row_at(event.y_root))
            return "break"
        return None

    def _pick(self, row: int):
        if not (0 <= row < len(self.texts)) or not self.enabled[row]:
            return
        value = self.dropdown._values[row]
        self.destroy()
        self.dropdown._command(value)      # (what the entries of the dropdown menu call)

    def destroy(self):
        try:
            self.grab_release()
        except tk.TclError:
            pass
        super().destroy()


_open_dropdown_menu_native = ctk.CTkOptionMenu._open_dropdown_menu


def _open_dropdown_menu_long(self):
    """Long lists get the scrollable popup, short ones keep the menu of the system."""
    if len(self._values) > LONG_LIST:
        ListPopup(self, invisible=POPUPS_INVISIBLE)
    else:
        _open_dropdown_menu_native(self)


ctk.CTkOptionMenu._open_dropdown_menu = _open_dropdown_menu_long


def tr_status(status: str) -> str:
    """Decoding status (likely / hypothesis) in the active language."""
    return {"likely": tr("likely"), "hypothesis": tr("hypothesis")}.get(status, status)


def tr_label(text: str) -> str:
    """Translate a label; a trailing ' – assumption' is translated separately (the label itself is mostly a format name)."""
    suffix = " – assumption"
    if text.endswith(suffix):
        return tr_label(text[:-len(suffix)]) + tr(suffix)
    out = tr(text)
    if out == text and LANG != SOURCE_LANGUAGE:      # generated format labels: replace single words (catalog entry "_label_words")
        for word, replacement in TRANSLATIONS.get(LANG, {}).get("_label_words", {}).items():
            out = re.sub(r"\b" + re.escape(word) + r"\b", replacement, out)
    return out


def translate_db(node):
    """Copy of a parameter database with the texts a user reads (notes, reasons, messages, labels, choices) in the active language."""
    if LANG == SOURCE_LANGUAGE:
        return node
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in ("note", "reason", "text", "message", "message_4k", "message_2k", "help") and isinstance(value, str):
                out[key] = tr(value)
            elif key == "label" and isinstance(value, str):
                out[key] = tr_label(value)
            elif key == "choices" and isinstance(value, dict):
                out[key] = {k: tr_label(v) if isinstance(v, str) else v for k, v in value.items()}
            elif key in ("evidence", "values", "match", "set", "when", "requires") or not isinstance(value, (dict, list)):
                out[key] = value
            else:
                out[key] = translate_db(value)
        return out
    if isinstance(node, list):
        return [translate_db(v) for v in node]
    return node


WINDOWS_LANGUAGE_NAMES = {"german": "de", "english": "en", "spanish": "es", "italian": "it", "french": "fr", "portuguese": "pt", "russian": "ru", "indonesian": "id"}


def match_language(name: str, available) -> str | None:
    """Catalog code for an operating-system locale name such as 'pt_BR', 'fr_CA', 'de-DE' or 'Portuguese_Brazil' (None if there is none).
    Portuguese: Brazil (pt_BR) has its own catalog, every other region and the bare 'pt' use the European one ('pt') if it exists
    (the bare 'pt' without a region goes to Brazil, which has far more speakers)."""
    if not name:
        return None
    name = name.replace("-", "_")
    base, _sep, region = name.partition("_")
    base = WINDOWS_LANGUAGE_NAMES.get(base.lower(), base.lower())
    region = region.split(".")[0].upper()
    if region in ("BRAZIL", "BRASIL"):
        region = "BR"
    if base == "zh" or base.startswith("chinese"):
        # Chinese: traditional characters (Taiwan, Hong Kong, Macau, script Hant) or simplified (everything else, also the bare "zh")
        tokens = set(region.replace("-", "_").replace(" ", "_").split("_")) | set(base.replace("(", " ").replace(")", " ").split())
        traditional = bool(tokens & {"HANT", "TW", "HK", "MO", "TAIWAN", "HONG", "MACAU", "TRADITIONAL"} or "traditional" in base)
        order = ("zh_TW", "zh_CN") if traditional else ("zh_CN", "zh_TW")
        return next((code for code in order if code in available), None)
    if base == "pt":
        if region == "BR" or not region:
            return "pt_BR" if "pt_BR" in available else ("pt" if "pt" in available else None)
        return "pt" if "pt" in available else ("pt_BR" if "pt_BR" in available else None)
    if name in available:
        return name
    return base if base in available else None


def initial_language() -> str:
    """Saved choice, else the language of the operating system if there is a catalog for it, else English."""
    code = None
    if USE_SAVED_LANGUAGE:
        try:
            code = load_settings().get("language")
        except (AttributeError, TypeError):
            code = None
        code = code if isinstance(code, str) else None
        if code is None:
            try:
                code = match_language(locale.getlocale()[0] or "", available_languages())
            except (ValueError, TypeError):
                code = None
    return code if code in available_languages() else DEFAULT_LANGUAGE if DEFAULT_LANGUAGE in available_languages() else SOURCE_LANGUAGE


def init_language() -> None:
    """Load the catalogs and choose the language (idempotent)."""
    global LANG
    load_translations()
    LANG = initial_language() if USE_SAVED_LANGUAGE else LANG


def settings_path() -> Path:
    """Per-user settings file in the usual place of the operating system (no registry, always writable):
    Windows %APPDATA%, macOS ~/Library/Application Support, Linux $XDG_CONFIG_HOME or ~/.config.
    Portable mode: a settings.json next to the program (or the EXE) is used instead."""
    program_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    if (program_dir / SETTINGS_NAME).is_file():
        return program_dir / SETTINGS_NAME
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "SonyConfigEditor" / SETTINGS_NAME


def load_settings() -> dict:
    """Saved settings; anything unreadable, oversized or of the wrong type is ignored (the file is user-editable input)."""
    if not USE_SAVED_LANGUAGE:
        return {}
    try:
        path = settings_path()
        if path.stat().st_size > MAX_SETTINGS_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):      # RecursionError: deeply nested brackets in a small file
        return {}
    return data if isinstance(data, dict) else {}


def is_safe_dir(text: str) -> bool:
    """Folder from the settings file: plain local path, no control characters, must exist."""
    if len(text) >= 1024 or any(ord(c) < 32 for c in text) or text.startswith((chr(92) * 2, "//")):
        return False
    try:
        return Path(text).is_dir()
    except (OSError, ValueError):
        return False


def save_settings(**changes) -> None:
    """Merge the changes into the settings file (atomic write); failures are ignored, the program works without persistence."""
    if not USE_SAVED_LANGUAGE:
        return
    data = load_settings()
    data.update(changes)
    try:
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass


def save_language(code: str) -> None:
    save_settings(language=code)


def hexbytes_text(raw: str, count: int) -> str:
    """Values stored as decimal bytes ("18,52,86,120,") as hex digit pairs ("12345678"); raises ValueError for anything else."""
    items = [x.strip() for x in raw.split(",") if x.strip() != ""]
    if len(items) != count or not all(0 <= int(x) <= 255 for x in items):
        raise ValueError(raw)
    return "".join(f"{int(x):02X}" for x in items)


def hexbytes_raw(text: str, count: int, raw: str) -> str | None:
    """The reverse: ``count`` pairs of hex digits as the decimal bytes of the file (keeps a trailing comma of the old value); None when invalid."""
    text = text.strip().replace(" ", "")
    if len(text) != 2 * count or any(c not in "0123456789abcdefABCDEF" for c in text):
        return None
    return ",".join(str(int(text[i:i + 2], 16)) for i in range(0, len(text), 2)) + ("," if raw.rstrip().endswith(",") else "")


RECENT_LIMIT = 10


def clean_recent(value) -> list[str]:
    """The list of recent files from the settings file (user-editable input): plain local paths only, at most RECENT_LIMIT, no duplicates."""
    result: list[str] = []
    if not isinstance(value, list):
        return result
    for item in value:
        if (isinstance(item, str) and 0 < len(item) < 1024 and not any(ord(c) < 32 for c in item) and not item.startswith((chr(92) * 2, "//"))
                and item not in result):
            result.append(item)
    return result[:RECENT_LIMIT]


def with_recent(recent: list[str], path) -> list[str]:
    """The list with ``path`` moved to the front (newest first)."""
    text = str(path)
    return clean_recent([text] + [x for x in recent if x != text])


def saved_tab(value) -> str:
    """The tab (main menu) from the settings file: only a known key counts (the file is user-editable), otherwise the first tab."""
    return value if isinstance(value, str) and value in GROUP_ICONS else GROUPS[0][0]


# Widgets of all cached tables plus the one that is built. Windows allows about 10000 window objects per process; a widget gets its object when it is shown for
# the first time (measured: 5989 widgets, 1316 objects right after opening an ALL file, 5218 after every tab was shown). An ALL and a SCENE table fit, two ALL tables do not.
TABLE_WIDGET_BUDGET = 8600
TABLE_ESTIMATE = {"all": 5900, "scene": 2300, "user": 1500}
WINDOW_OBJECT_LIMIT = 6000  # with more window objects than this, tables that are not shown are destroyed before more is shown (a tab adds up to about 2600)
DISPOSE_SECONDS = 0.04      # a table that is no longer needed is destroyed in steps of about this length


GEOMETRY_PATTERN = re.compile(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)")


def window_settings(geometry: str, zoomed: bool, scale: float, previous: dict | None = None) -> dict | None:
    """Window state for the settings file from a raw Tk geometry string ("WxH+X+Y" in screen pixels). The size is stored in
    unscaled units (so that it fits another Windows scaling), the position as it is. A maximised window keeps the size and
    position of its normal state (``previous``)."""
    if zoomed:
        return dict(previous, zoomed=True) if previous else None
    match = GEOMETRY_PATTERN.fullmatch(geometry or "")
    if not match or scale <= 0:
        return None
    width, height, x, y = (int(g) for g in match.groups())
    return {"width": round(width / scale), "height": round(height / scale), "x": x, "y": y, "zoomed": False}


def restore_window(data, screen: tuple[int, int, int, int], scale: float) -> dict | None:
    """Checked window state from the settings file (user-editable input): ``screen`` is the virtual screen (x, y, width, height in
    pixels). The size is limited to the screen; the position is dropped (window is placed by the system) when too little of the
    window would be visible. Returns None for anything unusable."""
    if not isinstance(data, dict) or scale <= 0:
        return None
    numbers = [data.get(k) for k in ("width", "height")]
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        return None
    screen_x, screen_y, screen_w, screen_h = screen
    width = max(400, min(numbers[0], int(screen_w / scale)))
    height = max(300, min(numbers[1], int(screen_h / scale)))
    x, y = data.get("x"), data.get("y")
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in (x, y)):
        x = y = None
    else:
        pixel_w = int(width * scale)
        if not (screen_x - pixel_w + 120 <= x <= screen_x + screen_w - 120 and screen_y - 10 <= y <= screen_y + screen_h - 80):
            x = y = None
    return {"width": width, "height": height, "x": x, "y": y, "zoomed": data.get("zoomed") is True}


APPEARANCES = ("system", "light", "dark")      # customtkinter appearance modes: follow Windows / day / night
DEFAULT_APPEARANCE = "dark"


def initial_appearance() -> str:
    """Saved choice (the settings file is user-editable input: anything else is ignored), else night mode."""
    mode = load_settings().get("appearance")
    return mode if isinstance(mode, str) and mode in APPEARANCES else DEFAULT_APPEARANCE


SHOW_RAW_VALUES = True      # IDs and raw values in brackets behind the decoded text (the tests switch it off to keep their texts short)
RAW_COLOR = "#8a8a8a"


def with_raw(label: str, raw) -> str:
    """Decoded text plus the raw value in brackets: 'HG2 4600G30 (1)'."""
    return f"{label} ({raw})" if SHOW_RAW_VALUES else label   # (the labels of the databases are translated when the database is loaded)


def index_label(label: str) -> str:
    """Format list entries start with their index ('9 – 1920×1080 59.94p'): shown as '1920×1080 59.94p (9)'."""
    if SHOW_RAW_VALUES:
        m = re.match(r"^(\d+) – (.*)$", label)
        if m:
            return f"{m.group(2)} ({m.group(1)})"
    return label


def load_id_map() -> dict:
    """{model: {scene id: all id}}"""
    try:
        data = json.loads(ID_MAP_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {m: v["scene_to_all"] for m, v in data.items() if not m.startswith("_")}


def load_transfer_rules() -> dict:
    try:
        rules = json.loads(PARAM_DB_FILE.read_text(encoding="utf-8")).get("_transfer", {})
    except (OSError, ValueError):
        rules = {}
    return {"none": set(rules.get("none", [])), "first": set(rules.get("first", [])), "maps": rules.get("value_maps", {})}


# --------------------------------------------------------------------------- #
# SCENE file model
# --------------------------------------------------------------------------- #
class SceneFileError(Exception):
    pass


# Limits for files from outside: real camera files are below 4 KB, 420 lines, 56 values per ID and 153 characters per value.
MAX_FILE_BYTES = 64 * 1024
MAX_LINES = 2000
MAX_VALUE_CHARS = 512
MAX_VALUE_FIELDS = 128
MAX_NAME_CHARS = 64
ID_PATTERN = re.compile(r"\d{5}")
MAGIC_PATTERN = re.compile(r"V\d{2}\.\d{2}\^*")
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,31}")
VALUE_PATTERN = re.compile(r"[ -~ -ÿ]*")      # printable latin-1, no control characters


@dataclass
class SceneFile:
    name: str = ""
    model: str = ""
    params: dict = field(default_factory=dict)  # id (str, 5 digits) -> raw value
    checksum_ok: bool = True
    path: Path | None = None
    number: str = ""   # file number 000-999 (the file name NNN.SCENE / NNN.ALL / NNN.USER), empty if the file name is not a number
    magic: str = SCENE_MAGIC   # version line of the container, written back as it was read

    @staticmethod
    def _checksum(body: str) -> str:
        return hashlib.md5(body.encode("latin-1")).hexdigest()

    @classmethod
    def parse(cls, text: str, path: Path | None = None) -> "SceneFile":
        if len(text) > MAX_FILE_BYTES:
            raise SceneFileError(tr("File too large for a SCENE file."))
        text = text.replace("\r\n", "\n")
        lines = text.split("\n")
        if len(lines) < 5:
            raise SceneFileError(tr("File too short for a SCENE file."))
        if len(lines) > MAX_LINES:
            raise SceneFileError(tr("File has too many lines for a SCENE file."))
        stored_sum, magic, name_line, model = lines[0], lines[1], lines[2], lines[3]
        if not MAGIC_PATTERN.fullmatch(magic):
            raise SceneFileError(tr("Unknown format: {magic}").format(magic=repr(magic[:40])))
        if len(name_line) > MAX_NAME_CHARS or not VALUE_PATTERN.fullmatch(name_line):
            raise SceneFileError(tr("Invalid name in the file."))
        if not MODEL_PATTERN.fullmatch(model.strip()):
            raise SceneFileError(tr("Invalid model entry in the file."))
        body = text.split("\n", 1)[1]
        scene = cls(
            name=name_line.rstrip("^"),
            model=model.strip(),
            checksum_ok=stored_sum.strip().lower() == cls._checksum(body),
            path=path,
            magic=magic,
        )
        for line in lines[4:]:
            if line.startswith("%%%%") or not line.strip():
                continue
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or not ID_PATTERN.fullmatch(key):
                raise SceneFileError(tr("Invalid line: {line}").format(line=repr(line[:40])))
            if key in scene.params:
                raise SceneFileError(tr("ID {id} occurs more than once.").format(id=key))
            if len(value) > MAX_VALUE_CHARS or value.count(",") >= MAX_VALUE_FIELDS or not VALUE_PATTERN.fullmatch(value):
                raise SceneFileError(tr("Invalid value for ID {id}.").format(id=key))
            scene.params[key] = value
        return scene

    @classmethod
    def load(cls, path: Path) -> "SceneFile":
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)      # never read more than the limit, whatever the file claims
        if len(data) > MAX_FILE_BYTES:
            raise SceneFileError(tr("File too large for a SCENE file."))
        return cls.parse(data.decode("latin-1"), Path(path))

    def serialize(self) -> str:
        body_lines = [
            self.magic,
            self.name[: SCENE_NAME_WIDTH - 1].ljust(SCENE_NAME_WIDTH, "^"),
            self.model,
            *(f"{k}={v}" for k, v in sorted(self.params.items())),
            SCENE_FOOTER,
        ]
        body = "\n".join(body_lines) + "\n"
        return f"{self._checksum(body)}\n{body}"

    def save(self, path: Path | None = None) -> None:
        """Write the file completely or not at all: a full or removed memory card must not leave a cut-off file in place of the old one."""
        target = Path(path or self.path)
        data = self.serialize().encode("latin-1")
        temp = target.with_name(f"{target.name}.tmp")
        try:
            with open(temp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        except OSError:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise
        self.path = target
        self.checksum_ok = True


class SceneSession:
    """Holds one parameter set per file type (SCENE / ALL / USER) and camera model, so switching back and forth loses nothing.

    store[key]    full parameter set of that profile (key = "<kind>:<model>", incl. values the other profile cannot express)
    baseline[key] state when the profile was last entered; only differences to it are carried over when leaving,
                  so values the other profile cannot express (e.g. BT.2020, ALL-only settings) survive a round trip.
    Between SCENE and ALL only the IDs of id_map.json are carried over (same value shape required); the user menu (USER) is a file of its own, nothing is carried over.
    """

    def __init__(self, scene: SceneFile, param_db: dict, rules: dict, kind: str = "scene"):
        self.scene = scene
        self.db = param_db
        self.rules = rules
        self.kind = kind
        self.model = scene.model
        self.id_maps = load_id_map()
        self.store = {self.key: scene.params}
        self.baseline = {self.key: dict(scene.params)}

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.model}"

    @staticmethod
    def _template(model: str, kind: str = "scene") -> dict | None:
        if kind == "user":      # a user menu starts empty (no sample file of a camera is used as a template)
            return empty_user_params(model)
        path = TEMPLATE_DIR / f"{model}.{kind.upper()}"
        try:
            return template_params(path)
        except (OSError, SceneFileError):
            return None

    def can_switch_kind(self) -> bool:
        """SCENE <-> ALL (needs the ID mapping of the model and a template of both types)."""
        return self.model in self.id_maps and all(self._template(self.model, k) is not None for k in ("scene", "all"))

    def can_reach(self, target: str) -> bool:
        """The profile of the given type can be shown: SCENE <-> ALL as can_switch_kind; the user menu (.USER) is a file of its own, it needs a
        template (or a profile that was visited before) for the model, and so does the way back to SCENE / ALL when the file was opened as .USER."""
        if target == self.kind:
            return True
        if "user" not in (self.kind, target):
            return self.can_switch_kind()
        return f"{target}:{self.model}" in self.store or self._template(self.model, target) is not None

    def _valid_for(self, key: str, value: str, model: str) -> bool:
        spec = (self.db.get(key) or {}).get("widget") or {}
        parts = [p.strip() for p in value.split(",")]
        for field in spec.get("fields", []):
            idx = field.get("index")
            if idx is None or idx >= len(parts):
                continue
            allowed = field.get("only_models", {}).get(parts[idx])
            if allowed is not None and model not in allowed:
                return False
        return True

    def _scene_id(self, key: str) -> str:
        """Transfer rules are written with SCENE IDs: translate an ID of an ALL file (IDs without a SCENE equivalent stay as they are)."""
        if self.kind == "scene":
            return key
        reverse = {a: sc for sc, a in self.id_maps.get(self.model, {}).items()}
        return reverse.get(key, key)

    @staticmethod
    def mapped_value(rules: dict, rule_key: str, value: str, src_model: str, dst_model: str) -> str | None:
        """Value of another model for the same menu position (value_maps, e.g. Master Black), None if not known."""
        return rules.get("maps", {}).get(rule_key, {}).get(f"{src_model}>{dst_model}", {}).get(value.strip())

    def _carry(self, key: str, value: str, target: dict, model: str) -> bool:
        """Copy one value into target if the rules allow it. Returns True if copied."""
        rule_key = self._scene_id(key)
        if key in target:
            mapped = self.mapped_value(self.rules, rule_key, value, self.model, model)
            if mapped is not None:
                target[key] = mapped
                return True
        if rule_key in self.rules["none"] or key not in target:
            return False
        src, dst = value.split(","), target[key].split(",")
        if rule_key in self.rules["first"]:
            dst[0] = src[0]
            new = ",".join(dst)
        elif len(src) == len(dst):
            new = value
        else:
            return False
        if not self._valid_for(key, new, model):
            return False
        target[key] = new
        return True

    def _normalize(self, target: dict):
        """Do what the camera does by itself with the carried values: White Clip is switched off with S-Log2/S-Log3 (FS7M2 test, 2026-10-08)."""
        if self.kind == "scene":
            slog = target.get("00022") == "1" or target.get("00143") == "1"
            if slog and "00068" in target:
                target["00068"] = "0"
        elif self.kind == "all":
            flags = [target.get(k) for k in ("00039", "00041", "00190")]
            slog3 = None not in flags and all(f == "0" for f in flags) and target.get("00044") == "0"
            if (target.get("00044") == "1" or slog3) and "00125" in target:
                target["00125"] = "0"

    def _switch_user(self, target_model: str) -> dict:
        """Convert a user menu to the other camera model item by item: the menu items the target model does not offer are left out (and come back when you
        switch back), the flags the target model lacks are dropped, the flags it has in addition are switched on for the items that are in the menu."""
        source_key, target_key = self.key, f"user:{target_model}"
        src = self.store[source_key]
        prior = self.store.get(target_key)
        report = {"copied": 0, "kept": 0, "hidden": 0, "added": 0, "template": False}

        def items_of(params):
            out = []
            for slot in range(1, USER_SLOTS + 1):
                raw = params.get(f"{slot:05d}", "0,0")
                code = raw.split(",")[0].strip()
                if code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE:
                    out.append((int(code) - USER_MENU_BASE, raw))
            return out

        not_here, not_there = user_menu_not_on(self.model), user_menu_not_on(target_model)
        mine = items_of(src)
        keep = [(n, raw) for n, raw in mine if n not in not_there]
        report["copied"], report["hidden"] = len(keep), len(mine) - len(keep)
        kept_numbers = {n for n, _raw in keep}
        extra = [(n, raw) for n, raw in items_of(prior) if n in not_here and n not in kept_numbers] if prior else []      # items only the target model has
        slots = (keep + extra)[:USER_SLOTS]
        lacks_src, lacks_dst = user_menu_missing_flags(self.model), user_menu_missing_flags(target_model)
        target = dict(prior) if prior else {k: v for k, v in src.items() if k > f"{USER_SLOTS:05d}" and k not in lacks_dst}
        for flag in lacks_src - lacks_dst:      # flags only the target model has
            target.setdefault(flag, "0")
        for flag in list(target):
            if flag > f"{USER_SLOTS:05d}" and flag in src:
                target[flag] = src[flag]
        in_menu = {n for n, _raw in slots}
        owners = load_user_menu_flags()
        was_in_menu = {n for n, _raw in items_of(prior)} if prior else set()
        for number in in_menu - was_in_menu:      # an item that is new in the target: its flags the source did not have are on (all sub-elements, the camera's default)
            for flag in owners.get(number, []):
                if flag in lacks_src and flag not in lacks_dst and flag in target:
                    target[flag] = "1"
                    report["added"] += 1
        for slot in range(1, USER_SLOTS + 1):
            target[f"{slot:05d}"] = slots[slot - 1][1] if slot <= len(slots) else "0,0"
        self.store[target_key] = target
        self.baseline[target_key] = dict(target)
        self.model = target_model
        self.scene.model = target_model
        self.scene.params = target
        return report

    def switch(self, target_model: str) -> dict:
        """Switch the camera model. Returns counts for display."""
        source_key, target_key = self.key, f"{self.kind}:{target_model}"
        report = {"copied": 0, "kept": 0, "hidden": 0, "added": 0, "template": False}
        if target_model == self.model:
            return report
        if self.kind == "user":
            return self._switch_user(target_model)
        src = self.store[source_key]
        edited = {k: v for k, v in src.items() if self.baseline[source_key].get(k) != v}
        if target_key in self.store:
            target = self.store[target_key]
            candidates = edited
        else:
            tpl = self._template(target_model, self.kind)
            report["template"] = tpl is not None
            target = dict(tpl) if tpl is not None else dict(src)
            candidates = src
        for key, value in candidates.items():
            if key not in target:
                continue
            if self._carry(key, value, target, target_model):
                report["copied"] += 1
            else:
                report["kept"] += 1  # model specific / other shape / invalid: target keeps its own value
        report["hidden"] = sum(1 for k in src if k not in target)
        report["added"] = sum(1 for k in target if k not in src)
        self._normalize(target)
        self.store[target_key] = target
        self.baseline[target_key] = dict(target)
        self.model = target_model
        self.scene.model = target_model
        self.scene.params = target
        return report

    def _kind_map(self, source_kind: str, target_kind: str) -> dict:
        scene_to_all = self.id_maps.get(self.model, {})
        if source_kind == "scene":
            return dict(scene_to_all)
        return {a: s for s, a in scene_to_all.items()}

    def switch_kind(self, target_kind: str) -> dict:
        """Switch between SCENE and ALL. Only mapped IDs are carried over; everything else stays in its own profile."""
        report = {"copied": 0, "unmapped": 0, "template": False}
        if target_kind == self.kind or not self.can_reach(target_kind):
            return report
        source_key, target_key = self.key, f"{target_kind}:{self.model}"
        src = self.store[source_key]
        mapping = {} if "user" in (self.kind, target_kind) else self._kind_map(self.kind, target_kind)      # the user menu has nothing in common with the others
        if target_key in self.store:
            target = self.store[target_key]
            candidates = {k: v for k, v in src.items() if self.baseline[source_key].get(k) != v}
        else:
            target = dict(self._template(self.model, target_kind))
            report["template"] = True
            candidates = src
        for key, value in candidates.items():
            tid = mapping.get(key)
            if tid is not None and tid in target and len(value.split(",")) == len(target[tid].split(",")):
                target[tid] = value
                report["copied"] += 1
            elif tid is None and "user" not in (self.kind, target_kind):
                report["unmapped"] += 1
        self.store[target_key] = target
        self.baseline[target_key] = dict(target)
        self.kind = target_kind
        self.scene.params = target
        return report


def import_candidates(src: SceneFile, src_kind: str, dst_params: dict, dst_kind: str, dst_model: str,
                      dst_db: dict, rules: dict) -> tuple[list[dict], str]:
    """Which values of file `src` can be imported into the current file (any combination of SCENE/ALL and Mk1/Mk2; a USER file only with a USER file of the same model).

    Same type and model: IDs are identical. Otherwise the values go through the SCENE ID space (id_map.json for ALL <-> SCENE,
    transfer rules and `only_models` for model differences). Returns (items, reason); reason is set if nothing can be mapped.
    Item: {"tid", "name", "known", "cur", "new", "differs"}; values that need a different shape are left out.
    """
    id_maps = load_id_map()
    same = src_kind == dst_kind and src.model == dst_model
    if src_kind == dst_kind == "user" and src.model != dst_model:
        return [], tr("A user menu file of another camera model cannot be used: the camera accepts only user menu files of its own model.")
    if "user" in (src_kind, dst_kind) and src_kind != dst_kind:
        return [], tr("A user menu file can only be compared with or imported from another user menu file.")
    if same:
        pairs = [(k, k, k) for k in src.params if k in dst_params]
    else:
        if src_kind == "scene":
            to_scene = {k: k for k in src.params}
        elif src.model in id_maps:
            to_scene = {a: sc for sc, a in id_maps[src.model].items()}
        else:
            return [], tr("There is no mapping to SCENE IDs for ALL files of the {model} yet.").format(model=src.model)
        if dst_kind == "scene":
            from_scene = {k: k for k in dst_params}
        elif dst_model in id_maps:
            from_scene = dict(id_maps[dst_model])
        else:
            return [], tr("There is no mapping to SCENE IDs for ALL files of the {model} yet.").format(model=dst_model)
        pairs = [(sid, to_scene[sid], from_scene[to_scene[sid]]) for sid in src.params
                 if sid in to_scene and to_scene[sid] in from_scene and from_scene[to_scene[sid]] in dst_params]
    checker = SceneSession(SceneFile(model=dst_model, params=dict(dst_params)), dst_db, rules, dst_kind)
    items = []
    for sid, scene_id, tid in pairs:
        value, cur = src.params[sid], dst_params[tid]
        src_parts, cur_parts = value.split(","), cur.split(",")
        if not same:
            mapped = SceneSession.mapped_value(rules, scene_id, value, src.model, dst_model) if src.model != dst_model else None
            if mapped is not None:
                info = dst_db.get(tid)
                items.append({"tid": tid, "name": info["name"] if info else "", "known": info is not None, "cur": cur, "new": mapped,
                              "differs": mapped != cur})
                continue
            if scene_id in rules["none"]:
                continue
            if scene_id in rules["first"]:
                cur_parts[0] = src_parts[0]
                src_parts = cur_parts
                value = ",".join(src_parts)
        if len(src_parts) != len(cur_parts):
            continue
        if not same and src.model != dst_model and not checker._valid_for(tid, value, dst_model):
            continue
        info = dst_db.get(tid)
        items.append({"tid": tid, "name": info["name"] if info else "", "known": info is not None, "cur": cur, "new": value,
                      "differs": value != cur})
    items.sort(key=lambda i: i["tid"])
    return items, ""


def raw_to_step(raw: int, unit: float, sign: int = 1, trunc: bool = False) -> int:
    """Menu step of a raw value. With trunc the raw value may lie between two steps (the wheel is finer than the display): the camera then
    shows the step cut towards zero (a small tolerance keeps values we wrote ourselves, step x unit rounded, on their step)."""
    x = sign * raw / unit
    if trunc:
        return int(abs(x) + 0.05) * (1 if x >= 0 else -1)
    return round(x)


def clean_name(name: str) -> str:
    """Menu name without the trailing explanations of the database names ('(menu step -99..+99)', '(?)')."""
    previous = None
    while previous != name:
        previous = name
        name = re.sub(r"\s*\([^()]*\)\s*$", "", name).strip()
    return name or "?"


def diff_path(tid: str, info: dict | None, full_name: bool = False) -> str:
    """Readable path of a parameter in the camera menu, for example 'Paint/White Clip/White Clip Level' (no IDs for known parameters)."""
    if not info:
        return f"{tr('Unknown')}/ID {tid}"
    sub = info.get("subgroup", "Other").replace(" › ", "/")
    return f"{sub}/{info['name'] if full_name else clean_name(info['name'])}"


def describe_value(info: dict | None, raw: str, params: dict) -> str:
    """Readable text of a raw value (choice names, steps, percentages ...); the raw text if the value cannot be decoded."""
    widget = (info or {}).get("widget")
    if not widget:
        return raw
    parts = [x.strip() for x in raw.split(",")]
    kind = widget.get("type")
    try:
        if kind == "choice":
            return widget["choices"].get(",".join(parts), widget["choices"].get(parts[0], raw))      # a choice can be a pair of values (Time Zone: hours,minutes)
        if kind == "checkbox":
            return tr("On") if parts[widget.get("index", 0)] == widget.get("on", "1") else tr("Off")
        if kind == "hexbytes":
            return hexbytes_text(raw, widget.get("count", 4))
        if kind == "counter":
            number = int(parts[widget["index"]])
            scale = widget.get("scale")
            text = f"{number * scale:.{widget.get('decimals', 2)}f}" if scale else str(number)
            return f"{text} {widget['unit']}".strip() if widget.get("unit") else text
        if kind == "fields":
            return ", ".join(f["choices"].get(parts[f["index"]], parts[f["index"]]) if "choices" in f else parts[f["index"]] for f in widget["fields"])
        if kind == "stepfields":
            out = []
            for f in widget["fields"]:
                value = parts[f["index"]]
                if "choices" in f:
                    text = f["choices"].get(value, value)
                else:
                    lo, hi = f["range"] if "range" in f else widget["range"]
                    step = max(lo, min(hi, raw_to_step(int(value), f.get("unit", widget["unit"]), f.get("sign", 1), f.get("trunc", False))))
                    text = f"{step:+d}" if lo < 0 else str(step)
                out.append(f"{f['label']} {text}" if len(widget["fields"]) > 1 and "choices" not in f else text)
            return ", ".join(out)
        if kind == "axis_pairs":
            axes, unit = widget["axes"], widget["unit"]
            out = []
            for i, axis in enumerate(axes):
                hue, sat = round(int(parts[widget["hue_start"] + i]) / unit), round(int(parts[widget["sat_start"] + i]) / unit)
                if hue or sat:
                    out.append(f"{axis} {hue:+d}/{sat:+d}")
            return "; ".join(out) or tr("all 0")
        if kind == "derived":
            for option in widget["options"]:
                if all(params.get(pid, "").split(",")[int(field)].strip() == want for pid, fields in option["match"].items() for field, want in fields.items()):
                    return option["label"]
        if kind == "multichoice":
            texts = []
            for selector in widget["selectors"]:
                for option in selector["options"]:
                    if all(parts[int(field)] == want for field, want in option["values"].items()):
                        texts.append(option["label"])
                        break
            if texts:
                return " / ".join(texts)
    except (KeyError, IndexError, ValueError, TypeError):
        pass
    return raw


def build_diff_rows(items: list[dict], cur_params: dict, db: dict, user: bool = False) -> list[dict]:
    """Rows of the difference view in camera-menu order: {"path", "left", "right", "differs", "tid"} (parts of combined rows are left out).
    ``user``: the files are user menu files: slots show the menu item names, flags the sub-element they belong to."""
    if user:
        return build_user_diff_rows(items, cur_params)
    new_params = dict(cur_params)
    for item in items:
        new_params[item["tid"]] = item["new"]
    group_rank = {g: i for i, (g, _t) in enumerate(GROUPS)}

    def order(item):
        info = db.get(item["tid"])
        sub = info.get("subgroup", "Other") if info else ""
        return (group_rank.get(menu_of(info), 9),
                SUBGROUP_ORDER.index(sub) if sub in SUBGROUP_ORDER else len(SUBGROUP_ORDER), sub, info.get("order", 99) if info else 99, item["tid"])

    rows = []
    for item in sorted(items, key=order):
        info = db.get(item["tid"])
        if info and info.get("covered_by"):
            continue
        rows.append({"path": diff_path(item["tid"], info), "tid": item["tid"], "differs": item["differs"],
                     "left": describe_value(info, item["cur"], cur_params), "right": describe_value(info, item["new"], new_params)})
    seen: set[str] = set()
    for row in rows:          # a second parameter with the same short path: full name first, the ID as the last resort
        if row["path"] in seen:
            row["path"] = diff_path(row["tid"], db.get(row["tid"]), full_name=True)
            if row["path"] in seen:
                row["path"] += f" [ID {row['tid']}]"
        seen.add(row["path"])
    return rows


def build_user_diff_rows(items: list[dict], cur_params: dict) -> list[dict]:
    """Difference rows of two user menu files: 'User menu/Slot 3' with the item names, then the sub-element selections 'User menu/<item>/<sub-element>' (On/Off);
    flags that belong to no known item are listed by ID at the end."""
    new_params = dict(cur_params)
    for item in items:
        new_params[item["tid"]] = item["new"]
    names = load_user_menu_names()
    owners = user_flag_owners()

    def item_text(raw: str) -> str:
        code = raw.split(",")[0].strip()
        if code == "0":
            return tr("(empty)")
        if code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE:
            number = int(code) - USER_MENU_BASE
            return names.get(str(number)) or tr("ID {number}").format(number=number)
        return raw

    slots, flags, rest = [], [], []
    for item in items:
        tid = item["tid"]
        if tid.isdigit() and 1 <= int(tid) <= USER_SLOTS:
            slots.append({"path": f"{tr('User menu')}/{tr('Slot {number}').format(number=int(tid))}", "tid": tid, "differs": item["differs"],
                          "left": item_text(item["cur"]), "right": item_text(item["new"])})
        elif tid in owners:
            name, sub = owners[tid]
            on, off = tr("On"), tr("Off")
            flags.append({"path": f"{tr('User menu')}/{name}/{sub or tr('(item)')}", "tid": tid, "differs": item["differs"],
                          "left": on if item["cur"].strip() == "1" else off, "right": on if item["new"].strip() == "1" else off})
        else:
            rest.append({"path": f"{tr('Unknown')}/ID {tid}", "tid": tid, "differs": item["differs"], "left": item["cur"], "right": item["new"]})
    flags.sort(key=lambda r: (r["path"], r["tid"]))
    return slots + flags + rest


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
def fit_dialog(window, app, width_factor: float, height_factor: float) -> None:
    """Size of a dialog as a share of the program window, never larger than the screen. customtkinter scales the size of its own windows by itself,
    so the sizes are in unscaled units (the physical size of the program window divided by the scaling)."""
    scale = ctk.ScalingTracker.get_window_scaling(window)
    width = min(int(app.winfo_width() / scale * width_factor), int(window.winfo_screenwidth() / scale * 0.95))
    height = min(int(app.winfo_height() / scale * height_factor), int(window.winfo_screenheight() / scale * 0.85))
    window.geometry(f"{width}x{height}")


def sub_heading(sub: str, with_menu: bool = False) -> str:
    """Heading of a sub-group ("System › Country") in the language of the camera menu: the catalog translates the whole text (key "System › Country"), the
    value is the name of the menu item as the camera shows it; without a translation the English name. `with_menu` adds the translated menu name."""
    menu, sep, name = sub.partition(" › ")
    if not sep or menu not in MENU_OF_PREFIX:
        return tr(sub)
    shown = tr(sub)
    shown = name if shown == sub else shown
    return f"{tr(menu)} › {shown}" if with_menu else shown


class ImportDialog(ctk.CTkToplevel):
    """List of importable values with check boxes (select all / none / invert). `result` = chosen items or None."""

    def __init__(self, app, items: list[dict], source_text: str, invisible: bool = False):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)   # tests: never show a window to the user (set before anything is built)
        self.app, self.items, self.result, self.source_text = app, items, None, source_text
        self.title(tr("Import from {source}").format(source=source_text))
        fit_dialog(self, app, 0.85, 0.9)
        make_transient(self, app)
        c = app._c
        self.vars = [tk.BooleanVar(value=i["known"] and i["differs"]) for i in items]
        top = ctk.CTkFrame(self)
        top.pack(fill="x", padx=8, pady=(8, 2))
        self.var_search = tk.StringVar()
        ctk.CTkLabel(top, text=tr("Search")).pack(side="left", padx=(8, 4))
        search = ctk.CTkEntry(top, textvariable=self.var_search, width=200, height=26)
        search.pack(side="left", padx=4)
        Tooltip(search, tr("Shows only the values whose ID, name or value contains all of these words."), delay=HELP_DELAY)
        self.var_diff = tk.BooleanVar(value=True)
        self.var_known = tk.BooleanVar(value=False)
        for text, var, help_text in ((tr("differences only"), self.var_diff, tr("Hides the values that are the same in both files.")),
                                     (tr("known only"), self.var_known, tr("Hides the values the program has no name for yet (raw IDs)."))):
            box = ctk.CTkCheckBox(top, text=text, variable=var, command=self._refilter, width=20, checkbox_width=20, checkbox_height=20)
            box.pack(side="left", padx=(12, 2))
            Tooltip(box, help_text, delay=HELP_DELAY)
        self.var_search.trace_add("write", lambda *_a: self._refilter())
        bar = ctk.CTkFrame(self)
        bar.pack(fill="x", padx=8, pady=2)
        for source, cmd, help_text in (("All", lambda: self._set_visible(lambda v, _i: True), tr("Ticks all the values shown in the list.")),
                                       ("None", lambda: self._set_visible(lambda v, _i: False), tr("Unticks all the values shown in the list.")),
                                       ("Invert selection", lambda: self._set_visible(lambda v, _i: not v), tr("Ticks what is not ticked and unticks what is ticked, for the values shown.")),
                                       ("Known only", lambda: self._set_visible(lambda _v, i: i["known"]),
                                        tr("Ticks only the values the program has a name for and unticks the others, among the values shown."))):
            button = ctk.CTkButton(bar, text=tr(source), width=app._tr_width(source, 110), height=26, command=cmd)
            button.pack(side="left", padx=(6, 2), pady=3)
            Tooltip(button, help_text, delay=HELP_DELAY)
        self.lbl_count = ctk.CTkLabel(bar, text="", text_color="gray")
        self.lbl_count.pack(side="right", padx=10)
        self.list = ctk.CTkScrollableFrame(self)
        self.list.pack(fill="both", expand=True, padx=8, pady=2)
        self.rows = []
        for item, var in zip(items, self.vars):
            new = item["new"] if len(item["new"]) <= 70 else item["new"][:67] + "…"
            cur = item["cur"] if len(item["cur"]) <= 70 else item["cur"][:67] + "…"
            label = item["name"] or tr("(unknown)")
            same_text = tr("(same)")      # no nested quotes inside an f-string (Python < 3.12)
            text = f"{item['tid']}  {label}:   {cur}  →  {new}" if item["differs"] else f"{item['tid']}  {label}:   {cur}  {same_text}"
            cb = tk.Checkbutton(self.list, text=text, variable=var, anchor="w", justify="left", command=self._update_count,
                                bg=c["bg"], fg=c["label"] if item["known"] else "#9a9a9a", selectcolor=c["entry"],
                                activebackground=c["bg"], activeforeground=c["text"], font=app._font)
            self.rows.append(cb)
        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.pack(fill="x", padx=8, pady=(2, 8))
        for text, width, command, side, help_text, extra in (
                ("Import selection", 150, self._ok, "right", tr("Takes over the ticked values into the open file (one undo step)."), {}),
                ("Import all known", 190, self._all_known, "right", tr("Takes over all values that have a name and differ, whatever is ticked."), {}),
                ("Cancel", 100, self.destroy, "right", tr("Closes the window without importing anything."), {"fg_color": "gray40", "hover_color": "gray30"}),
                ("Show differences", 170, self._show_diff, "left", tr("Opens the side-by-side comparison of the open file and the other file."), {})):
            button = ctk.CTkButton(foot, text=tr(text), width=app._tr_width(text, width), command=command, **extra)
            button.pack(side=side, padx=4)
            Tooltip(button, help_text, delay=HELP_DELAY)
        self._refilter()

    def _visible(self, idx: int) -> bool:
        item = self.items[idx]
        if self.var_diff.get() and not item["differs"]:
            return False
        if self.var_known.get() and not item["known"]:
            return False
        tokens = self.var_search.get().lower().split()
        hay = f"{item['tid']} {item['name']} {item['cur']} {item['new']}".lower()
        return all(t in hay for t in tokens)

    def _refilter(self):
        for idx, cb in enumerate(self.rows):
            if self._visible(idx):
                cb.pack(fill="x", anchor="w", padx=4)
            else:
                cb.pack_forget()
        self._update_count()

    def _set_visible(self, fn):
        for idx, var in enumerate(self.vars):
            if self._visible(idx):
                var.set(fn(var.get(), self.items[idx]))
        self._update_count()

    def _update_count(self):
        shown = sum(1 for i in range(len(self.items)) if self._visible(i))
        chosen = sum(1 for v in self.vars if v.get())
        self.lbl_count.configure(text=tr("{chosen} selected, {shown} of {total} shown").format(chosen=chosen, shown=shown, total=len(self.items)))

    def _show_diff(self):
        self.app.show_diff(self.items, self.source_text, parent=self)
        self.after(50, self.grab_set)         # the difference window had the input grab

    def _ok(self):
        self.result = [i for i, v in zip(self.items, self.vars) if v.get()]
        self.destroy()

    def _all_known(self):
        self.result = [i for i in self.items if i["known"] and i["differs"]]
        self.destroy()


class UserImportDialog(ctk.CTkToplevel):
    """Import of menu items from another user menu file: the items of that file with check boxes (the ones that are in the current menu already are not
    ticked), and where they go: to their own slots or behind the last filled slot. `result` = (chosen items, mode) or None."""

    def __init__(self, app, items: list[dict], present: set, source_text: str, invisible: bool = False, validate=None):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.app, self.items, self.result, self.source_text = app, items, None, source_text
        self.validate = validate      # (chosen items, mode) -> text of the problem, or "" when the import is possible
        self.title(tr("Import from {source}").format(source=source_text))
        fit_dialog(self, app, 0.6, 0.8)
        make_transient(self, app)
        ctk.CTkLabel(self, text=tr("Choose the menu items to take over. The sub-elements that were selected for an item come along."), anchor="w",
                     justify="left", wraplength=app._sc(560)).pack(fill="x", padx=12, pady=(10, 4))
        self.var_mode = tk.StringVar(value="append")
        for value, text, help_text in (("same", tr("At their own slots (a filled slot is replaced)"),
                                        tr("Each chosen menu item goes to the slot it has in the other file; a slot that is filled there is replaced.")),
                                       ("append", tr("Append behind the last filled slot, in their order"),
                                        tr("The chosen menu items go behind the last filled slot, in their order, as far as the 20 slots reach."))):
            radio = ctk.CTkRadioButton(self, text=text, variable=self.var_mode, value=value)
            radio.pack(anchor="w", padx=16, pady=2)
            Tooltip(radio, help_text, delay=HELP_DELAY)
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=8, pady=(6, 2))
        for source, command, help_text in (("All", lambda: self._set_all(True), tr("Ticks all menu items that are not in the menu yet.")),
                                           ("None", lambda: self._set_all(False), tr("Unticks all menu items."))):
            button = ctk.CTkButton(bar, text=tr(source), width=app._tr_width(source, 90), height=26, command=command)
            button.pack(side="left", padx=(6, 2))
            Tooltip(button, help_text, delay=HELP_DELAY)
        self.list = ctk.CTkScrollableFrame(self)
        self.list.pack(fill="both", expand=True, padx=8, pady=2)
        self.vars, self.available = [], []
        for item in items:
            here = item["number"] in present      # a menu item can be in the user menu only once: the ones that are there cannot be ticked
            var = tk.BooleanVar(value=not here)
            text = f"{tr('Slot {number}').format(number=item['slot'])}:  {item['name']}" + (f"   ({tr('already in the menu')})" if here else "")
            ctk.CTkCheckBox(self.list, text=text, variable=var, width=20, checkbox_width=20, checkbox_height=20, state="disabled" if here else "normal").pack(anchor="w", padx=6, pady=2)
            self.vars.append(var)
            self.available.append(not here)
        self.lbl_problem = ctk.CTkLabel(self, text="", text_color="#e06c3c", anchor="w", justify="left", wraplength=app._sc(560))
        self.lbl_problem.pack(fill="x", padx=12)
        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.pack(fill="x", padx=8, pady=(2, 8))
        for text, width, command, side, help_text, extra in (
                ("Import selection", 150, self._ok, "right", tr("Takes over the ticked menu items, with their sub-elements, into the open file (one undo step)."), {}),
                ("Cancel", 100, self.destroy, "right", tr("Closes the window without importing anything."), {"fg_color": "gray40", "hover_color": "gray30"}),
                ("Show differences", 170, self._show_diff, "left", tr("Opens the side-by-side comparison of the open file and the other file."), {})):
            button = ctk.CTkButton(foot, text=tr(text), width=app._tr_width(text, width), command=command, **extra)
            button.pack(side=side, padx=4)
            Tooltip(button, help_text, delay=HELP_DELAY)
        self.bind("<Escape>", lambda _e: self.destroy())

    def _set_all(self, value: bool):
        for var, available in zip(self.vars, self.available):
            var.set(value and available)

    def _show_diff(self):
        self.app.show_diff(self.app._user_import_diff_items, self.source_text, parent=self)
        self.after(50, self.grab_set)

    def _ok(self):
        chosen, mode = [i for i, v, ok in zip(self.items, self.vars, self.available) if v.get() and ok], self.var_mode.get()
        problem = self.validate(chosen, mode) if self.validate and chosen else ""
        self.lbl_problem.configure(text=problem)
        if problem:      # the window stays open: the choice can be changed
            self.bell()
            return
        self.result = (chosen, mode)
        self.destroy()


class DiffDialog(ctk.CTkToplevel):
    """Side-by-side difference of the current file and another file (like a file compare tool): menu paths instead of IDs,
    changed rows coloured, next/previous difference, all rows or only the differences."""

    def __init__(self, app, rows: list[dict], other_name: str, invisible: bool = False, parent=None):
        super().__init__(parent or app)      # `parent`: the window it is opened from (the import window), so that it stays on top of that one
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.app, self.rows, self.other_name = app, rows, other_name
        self.diff_rows = [i for i, r in enumerate(rows) if r["differs"]]
        self.current = 0 if self.diff_rows else -1       # index into diff_rows
        self.only_diffs = True
        self._lines: list[int] = []                      # row index of every line that is shown
        self.title(tr("Compare with {source}").format(source=other_name))
        fit_dialog(self, app, 0.9, 0.9)
        make_transient(self, parent or app)
        dark = ctk.get_appearance_mode() == "Dark"
        self._colors = {"diff": "#4a4220" if dark else "#fff3c4", "cell": "#7a6414" if dark else "#ffe08a", "sel": "#2d4a6d" if dark else "#cfe4ff",
                        "only": "#5a2f2f" if dark else "#ffd6d6"}
        bar = ctk.CTkFrame(self)
        bar.pack(fill="x", padx=8, pady=(8, 2))
        sources = (("Previous difference", "Alt+Up", self.previous_difference, tr("Jumps to the previous row that differs.")),
                   ("Next difference", "Alt+Down", self.next_difference, tr("Jumps to the next row that differs.")))
        for source, hint, command, help_text in sources:
            button = ctk.CTkButton(bar, text=f"{tr(source)}  ({hint})", width=app._tr_width(source, 150) + 60, height=26, command=command)
            button.pack(side="left", padx=(6, 2), pady=3)
            Tooltip(button, help_text, delay=HELP_DELAY)
        self.seg = ctk.CTkSegmentedButton(bar, values=[tr("Show full files") + "  (Ctrl+1)", tr("Show only differences") + "  (Ctrl+2)"], command=self._segment)
        self.seg.set(tr("Show only differences") + "  (Ctrl+2)")
        self.seg.pack(side="left", padx=(16, 2), pady=3)
        seg_help = tr("Shows all rows of both files or only the rows that differ.")
        for seg_button in self.seg._buttons_dict.values():      # (the segmented button itself cannot be bound: its parts can)
            Tooltip(seg_button, seg_help, delay=HELP_DELAY)
        self.lbl_count = ctk.CTkLabel(bar, text="", text_color="gray")
        self.lbl_count.pack(side="right", padx=10)
        font = app._font
        self.head = tk.Text(self, height=1, font=app._font_bold, bg=app._c["bg"], fg=app._c["label"], relief="flat", borderwidth=0, highlightthickness=0, wrap="none")
        self.head.pack(fill="x", padx=(10, 8))
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.text = tk.Text(body, font=font, bg=app._c["entry"], fg=app._c["text"], relief="flat", borderwidth=0, highlightthickness=0, wrap="none",
                            cursor="arrow", spacing1=app._sc(2), spacing3=app._sc(2))
        scroll = ctk.CTkScrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for name, color in (("diff", "diff"), ("current", "sel"), ("only", "only")):
            self.text.tag_configure(name, background=self._colors[color])
        self.text.tag_configure("cell", background=self._colors["cell"])
        self.text.tag_raise("cell", "diff")
        self._job = None
        self.text.bind("<Configure>", lambda _e: self._schedule_render())
        self.text.bind("<Button-1>", self._click)
        for seq, command in (("<Alt-Down>", self.next_difference), ("<F8>", self.next_difference), ("<Alt-Up>", self.previous_difference),
                             ("<Shift-F8>", self.previous_difference), ("<Control-Key-1>", self.show_full), ("<Control-Key-2>", self.show_differences),
                             ("<Escape>", self.destroy)):
            self.bind(seq, lambda _e, c=command: (c(), "break")[1])
        self.after(50, self._render)

    # -- content ----------------------------------------------------------- #
    def _clip(self, text: str, width: int) -> str:
        font = self.app._font
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    def _schedule_render(self):
        if self._job is not None:
            self.after_cancel(self._job)
        self._job = self.after(120, self._render)

    def _render(self):
        self._job = None
        width = max(self.text.winfo_width(), self.app._sc(600)) - self.app._sc(24)
        col_path, col_left = int(width * 0.42), int(width * 0.29)
        col_right = width - col_path - col_left
        tabs = (col_path, col_path + col_left)
        self.text.configure(tabs=tabs)
        self.head.configure(tabs=tabs, state="normal")
        self.head.delete("1.0", "end")
        self.head.insert("1.0", f"{tr('Path')}\t{tr('Current file')}\t{self.other_name}")
        self.head.configure(state="disabled")
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self._lines = []
        shown_diff_line = {}
        for idx, row in enumerate(self.rows):
            if self.only_diffs and not row["differs"]:
                continue
            line = len(self._lines) + 1
            self._lines.append(idx)
            left = self._clip(row["left"], col_left - self.app._sc(12))
            right = self._clip(row["right"], col_right - self.app._sc(12))
            path = self._clip(row["path"], col_path - self.app._sc(12))
            start = self.text.index("end-1c")
            self.text.insert("end", f"{path}\t{left}\t{right}\n")
            if row["differs"]:
                self.text.tag_add("diff", f"{line}.0", f"{line + 1}.0")          # up to the next line: the colour reaches the window edge
                self.text.tag_add("cell", f"{line}.{len(path) + 1}", f"{line + 1}.0")
            shown_diff_line[idx] = line
        self.text.configure(state="disabled")
        self._mark_current()
        self._update_count()

    def _mark_current(self):
        self.text.tag_remove("current", "1.0", "end")
        if self.current < 0:
            return
        idx = self.diff_rows[self.current]
        if idx in self._lines:
            line = self._lines.index(idx) + 1
            self.text.tag_add("current", f"{line}.0", f"{line + 1}.0")
            self.text.tag_raise("current")
            self.text.see(f"{line}.0")

    def _update_count(self):
        if not self.diff_rows:
            self.lbl_count.configure(text=tr("No differences"))
        else:
            self.lbl_count.configure(text=tr("Difference {n} of {total}").format(n=self.current + 1, total=len(self.diff_rows)))

    # -- commands ---------------------------------------------------------- #
    def next_difference(self):
        if self.diff_rows:
            self.current = (self.current + 1) % len(self.diff_rows)
            self._mark_current()
            self._update_count()

    def previous_difference(self):
        if self.diff_rows:
            self.current = (self.current - 1) % len(self.diff_rows)
            self._mark_current()
            self._update_count()

    def show_full(self):
        self.only_diffs = False
        self.seg.set(tr("Show full files") + "  (Ctrl+1)")
        self._render()

    def show_differences(self):
        self.only_diffs = True
        self.seg.set(tr("Show only differences") + "  (Ctrl+2)")
        self._render()

    def _segment(self, value: str):
        (self.show_differences if tr("Show only differences") in value else self.show_full)()

    def _click(self, event):
        """A click on a changed row makes it the current difference."""
        line = int(self.text.index(f"@{event.x},{event.y}").split(".")[0])
        if 1 <= line <= len(self._lines):
            idx = self._lines[line - 1]
            if idx in self.diff_rows:
                self.current = self.diff_rows.index(idx)
                self._mark_current()
                self._update_count()


def hue_hex(degrees: int) -> str:
    """Fully saturated colour of a hue angle (0 to 359 degrees) for the small colour field next to hue values."""
    r, g, b = colorsys.hsv_to_rgb((degrees % 360) / 360, 1.0, 1.0)
    return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


def hue_sat_hex(degrees: int, saturation: int) -> str:
    """One colour for hue (0 to 359 degrees) and saturation (-99 to +99): grey at -99, fully saturated at +99."""
    r, g, b = colorsys.hsv_to_rgb((degrees % 360) / 360, max(0, min(198, saturation + 99)) / 198, 1.0)
    return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


class ColorWheelDialog(ctk.CTkToplevel):
    """Colour wheel for Skin Detail: the angle is the hue (0 to 359 degrees, red to the right, counter-clockwise), the distance from the centre the
    saturation (centre -99, edge +99). A click calls ``on_pick(hue, saturation)`` and moves the mark; the window stays open until it is closed
    (Esc, the close button, a click outside of it)."""

    SIZE = 240      # unscaled pixels
    _images: dict = {}

    def __init__(self, app, hue: int, saturation: int, on_pick, invisible: bool = False, width: int = None):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.title(tr("Colour wheel"))
        make_transient(self, app)
        self.resizable(False, False)
        self._on_pick = on_pick
        self._size = max(120, app._sc(self.SIZE))
        ctk.CTkLabel(self, text=tr("Click a colour to set hue and saturation. The lines show the colour range (width)."), text_color="gray").pack(padx=16, pady=(14, 6))
        self.canvas = tk.Canvas(self, width=self._size, height=self._size, highlightthickness=0, bd=0, bg="#2b2b2b", cursor="hand2")
        self.canvas.pack(padx=16, pady=(0, 14))
        self._image = self._wheel_image(self._size)
        self.canvas.create_image(0, 0, image=self._image, anchor="nw")
        self._width = width
        self._draw(hue, saturation)
        self.canvas.bind("<Button-1>", self.click)
        self.bind("<Escape>", lambda _e: self.destroy())
        if not invisible:      # (hidden test windows never have the focus)
            self.bind("<FocusOut>", lambda _e: self.after(60, self._close_if_outside), add="+")      # a click outside closes the wheel
            self.after(80, self.focus_force)      # the wheel has the focus, so leaving it (a click elsewhere) can close it

    def _close_if_outside(self):
        """The focus left the window (a click on another window of the program or of the desktop): close it."""
        try:
            if not self.winfo_exists():
                return
            focused = self.focus_displayof()
            if focused is None or not str(focused).startswith(str(self)):
                self.destroy()
        except tk.TclError:
            pass

    def _draw(self, hue: int, saturation: int):
        """Mark of the chosen colour and, with a width, the guide lines of the colour range."""
        self.canvas.delete("marks")
        radius = self._size / 2
        angle, dist = math.radians(hue), (saturation + 99) / 198 * radius
        x, y = radius + math.cos(angle) * dist, radius - math.sin(angle) * dist
        mark = max(4, self._size // 40)
        self.canvas.create_oval(x - mark, y - mark, x + mark, y + mark, outline="black", width=2, tags="marks")
        self.canvas.create_oval(x - mark + 2, y - mark + 2, x + mark - 2, y + mark - 2, outline="white", width=1, tags="marks")
        if self._width is not None:      # guide lines: the colour range around the hue (assumption: the width is split evenly to both sides)
            self._guides(hue, self._width, saturation)

    def _guides(self, hue: int, width: int, saturation: int):
        radius, half = self._size / 2, width / 2
        arc_radius = max(radius * 0.12, (saturation + 99) / 198 * radius)      # the arc runs through the marked point (not at the edge)
        for colour, line in (("black", 3), ("white", 1)):
            for edge in {hue - half, hue + half}:
                angle = math.radians(edge)
                self.canvas.create_line(radius, radius, radius + math.cos(angle) * radius, radius - math.sin(angle) * radius, fill=colour, width=line, tags="marks")
            if width > 0:
                self.canvas.create_arc(radius - arc_radius, radius - arc_radius, radius + arc_radius, radius + arc_radius, start=hue - half, extent=width, style="arc", outline=colour, width=line, tags="marks")

    @classmethod
    def _wheel_image(cls, size: int):
        key = size
        image = cls._images.get(key)
        if image is None:
            image = tk.PhotoImage(width=size, height=size)
            radius = size / 2
            rows = []
            for py in range(size):
                cells = []
                for px in range(size):
                    dx, dy = px + 0.5 - radius, radius - (py + 0.5)
                    dist = math.hypot(dx, dy)
                    if dist > radius:
                        cells.append("#2b2b2b")
                        continue
                    cells.append(hue_sat_hex(round(math.degrees(math.atan2(dy, dx))) % 360, round(dist / radius * 198) - 99))
                rows.append("{" + " ".join(cells) + "}")
            image.put(" ".join(rows))
            cls._images[key] = image
        return image

    def pick_at(self, x: float, y: float) -> tuple:
        """Hue and saturation at a point of the wheel (the point is limited to the circle)."""
        radius = self._size / 2
        dx, dy = x - radius, radius - y
        dist = min(math.hypot(dx, dy), radius)
        hue = round(math.degrees(math.atan2(dy, dx))) % 360
        return hue, max(-99, min(99, round(dist / radius * 198) - 99))

    def click(self, event):
        hue, saturation = self.pick_at(event.x, event.y)
        self._draw(hue, saturation)
        self._on_pick(hue, saturation)


class MenuItem:
    """Stands in for a former toolbar button: configure(state=...) / cget("state") act on the menu entry."""

    def __init__(self, app, key: str):
        self.app, self.key = app, key

    def configure(self, **kw):
        if "state" in kw:
            self.app._set_menu_state(self.key, kw["state"])

    def cget(self, name):
        return self.app._menu_state.get(self.key) if name == "state" else None


MENU_TEXTS = ["New…", "Open…", "Save", "Save As…", "Import…", "Exit", "Undo", "Redo", "Find", "File", "Edit",
              "Language", "View", "Help", "About {app}…", "All", "None", "Invert selection", "Known only", "Miscellaneous", "Unknown", "Compare…", "Previous difference", "Next difference", "Expand all", "Collapse all"]   # texts that tr() gets through variables
ABOUT_TEXTS = [
    "Reads, converts and writes configuration files (SCENE, ALL and user menu files) of the Sony PXW-FS7 and PXW-FS7M2 cameras.",
    "Copyright (c) 2026 Lukas Himmelswanderer. Published under the MIT License.",
    "Unofficial, independent project: it is not affiliated with Sony and is neither supported nor reviewed by Sony. Sony, PXW-FS7 and PXW-FS7M2 and other product and brand names mentioned are the property of their respective owners and are used here only to name the compatible devices.",
    "The file formats were researched by comparing the author's own files in order to achieve interoperability. The program contains neither Sony software nor Sony material.",
    "Use at your own risk: the software is provided without any warranty (see license text). Files created with this program change settings of your camera. Before loading them, back up the current state (save an All File to the SD card). Flawless operation with every camera and every firmware cannot be guaranteed.",
    "Uses: customtkinter (MIT License), darkdetect (BSD License), packaging (BSD License), Pillow (MIT-CMU License) and the Python standard library (Tkinter, Tcl/Tk). The EXE is built with PyInstaller and contains its bootloader (GPL-2.0-or-later with an exception for the bundled program). The license texts are under \"Third-party licenses\".",
    "Thanks to Doug Jensen (Vortex Media) for his FS7 field guide and its scene files, which helped in understanding the formats:",
]


class LicenseDialog(ctk.CTkToplevel):
    """Shows the text of the LICENSE file, or of another notice file of the program folder (THIRD_PARTY_NOTICES.md)."""

    def __init__(self, app, invisible: bool = False, filename: str = "LICENSE", title: str = "License text", parent=None):
        parent = parent or app      # opened from the About dialog it belongs to that dialog, so it is not hidden behind it
        super().__init__(parent)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.title(tr(title))
        make_transient(self, parent)
        self.geometry("580x420")      # customtkinter scales the size of its own windows itself (no _sc here)
        box = ctk.CTkTextbox(self, wrap="word")
        box.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        try:
            text = (BASE_DIR / filename).read_text(encoding="utf-8")
        except OSError:
            text = tr("{file} not found.").format(file=filename)
        box.insert("1.0", text)
        box.configure(state="disabled")
        close = ctk.CTkButton(self, text=tr("Close"), width=app._tr_width("Close", 100), command=self.destroy)
        close.pack(pady=(0, 12))
        Tooltip(close, tr("Closes this window."), delay=HELP_DELAY)


def open_mail_client() -> bool:
    """Open the default mail program with a new message to the project address (Windows, macOS, Linux). Returns False on failure."""
    import subprocess
    import urllib.parse
    url = f"mailto:{CONTACT_EMAIL}?subject=" + urllib.parse.quote(f"{APP_NAME} {_version}")
    try:
        if sys.platform == "win32":
            os.startfile(url)                                  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
        return True
    except (OSError, ValueError):
        try:
            import webbrowser
            return bool(webbrowser.open(url))
        except Exception:
            return False


def open_web_page(url: str) -> bool:
    """Open a fixed web address of the program (About dialog) in the default browser. Returns False on failure."""
    try:
        import webbrowser
        return bool(webbrowser.open(url))
    except Exception:
        return False


LOGO_FILE = BASE_DIR / "assets" / "sonyconfigeditor.png"
ICON_FILE = BASE_DIR / "assets" / "sonyconfigeditor.ico"       # made by tools/make_icon.py; also embedded in the EXE (build_exe.bat)


def make_transient(window, master) -> None:
    """Dialog on top of its program window. Tk's transient() takes the dark title bar away again on Windows (it changes the window style after
    customtkinter has set the title bar colour), so the colour is set once more right after it; the window is still hidden then (customtkinter
    shows it a moment later), so the new title bar is there from the first moment."""
    window.transient(master)
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if ctk.get_appearance_mode() == "Dark" else 0)
        for attribute in (20, 19):      # DWMWA_USE_IMMERSIVE_DARK_MODE (Windows 10 20H1 and later / before)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except (tk.TclError, RuntimeError, OSError, AttributeError):
        pass


def apply_window_icon(window) -> None:
    """The program icon in the title bar and the taskbar (Windows). customtkinter puts its own icon on a window after about 200 ms: set ours later."""
    if sys.platform != "win32" or not ICON_FILE.is_file():
        return

    def put():
        try:
            window.iconbitmap(str(ICON_FILE))
        except (tk.TclError, RuntimeError):      # the window is gone already, or the file cannot be used: the default icon stays
            pass

    try:
        window.after(400, put)
    except (tk.TclError, RuntimeError):
        pass


def load_logo(size: int):
    """The program logo as a CTkImage of size x size logical pixels (None if the file is missing or unreadable)."""
    try:
        from PIL import Image
        with Image.open(LOGO_FILE) as img:
            img = img.convert("RGBA")
            box = img.getchannel("A").getbbox()      # the icon has a wide transparent margin: crop it, so the logo uses its full size
            if box:
                img = img.crop(box)
            img.thumbnail((512, 512))      # the original is larger than any display size; keep the scaled copy small
            return ctk.CTkImage(light_image=img, dark_image=img, size=(size, size))
    except (OSError, ImportError, ValueError):
        return None


class AboutDialog(ctk.CTkToplevel):
    """Name, version, licence, disclaimer."""

    def __init__(self, app, invisible: bool = False):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.app, self.invisible = app, invisible
        self.title(tr("About {app}").format(app=APP_NAME))
        make_transient(self, app)
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(padx=24, pady=(18, 8))
        head = ctk.CTkFrame(frame, fg_color="transparent")
        head.pack(anchor="w", pady=(0, 10))
        logo = load_logo(112)
        if logo is not None:
            ctk.CTkLabel(head, text="", image=logo).pack(side="left", padx=(0, 16))      # CTkImage scales with the Windows display scaling
        titles = ctk.CTkFrame(head, fg_color="transparent")
        titles.pack(side="left")
        ctk.CTkLabel(titles, text=APP_NAME, font=ctk.CTkFont(size=22, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(titles, text=tr("Version {version} ({date})").format(version=_version, date=_date), text_color="gray").pack(anchor="w")
        wrap = app._sc(560)
        self.texts = []
        for source in ABOUT_TEXTS:
            label = ctk.CTkLabel(frame, text=tr(source), wraplength=wrap, justify="left", anchor="w")
            label.pack(anchor="w", pady=(0, 8))
            self.texts.append(label)
        for url in THANKS_LINKS:
            thanks = ctk.CTkLabel(frame, text=url, text_color=app._c["accent"], anchor="w", cursor="hand2", font=ctk.CTkFont(underline=True))
            thanks.pack(anchor="w")
            thanks.bind("<Button-1>", lambda _e, u=url: open_web_page(u))
        tk.Frame(frame, height=max(2, app._sc(2)), bg="#8a8a8a").pack(fill="x", pady=10)      # line between the thanks links and the contact address
        link = ctk.CTkLabel(frame, text=CONTACT_EMAIL, text_color=app._c["accent"], anchor="w", cursor="hand2",
                            font=ctk.CTkFont(underline=True))
        link.pack(anchor="w")
        link.bind("<Button-1>", lambda _e: open_mail_client())
        Tooltip(link, tr("Opens your mail program with the address of the project."), delay=HELP_DELAY)
        self.link = link
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(pady=(0, 16))
        for text, width, command, help_text in (
                ("License text…", 130, self.show_license, tr("Shows the license of this program.")),
                ("Third-party licenses…", 170, lambda: self.show_license("THIRD_PARTY_NOTICES.md", "Third-party licenses"), tr("Shows the licenses of the components this program uses.")),
                ("Close", 100, self.destroy, tr("Closes this window."))):
            button = ctk.CTkButton(row, text=tr(text), width=app._tr_width(text, width), command=command)
            button.pack(side="left", padx=6)
            Tooltip(button, help_text, delay=HELP_DELAY)

    def show_license(self, filename: str = "LICENSE", title: str = "License text"):
        dialog = LicenseDialog(self.app, invisible=self.invisible, filename=filename, title=title, parent=self)
        if not self.invisible:
            dialog.after(50, dialog.grab_set)
            self.wait_window(dialog)


# The virtual monitor of the VF tab: display elements of the camera at their fixed places (positions measured in the figure of the manual,
# fractions of the picture), each with the name of its menu item (VF > Display On/Off, camera menu names stay English), an example text and the
# number in the manual's figure. anchor "w": x is the left edge, "e": the right edge, "c": the centre.
MONITOR_ELEMENTS = [
    ("shutter",      "Shutter Setting",       "1/48",             0.005, 0.030, "w", True,  1),
    ("gain",         "Gain Setting",          "ISO 800",          0.127, 0.030, "w", True,  3),
    ("recmode",      "Rec/Play Status",       "S&Q  A●Rec  B Stby", 0.258, 0.030, "w", True,  5),
    ("extraw_rec",   "Rec/Play Status (EXT RAW)",  "EXT RAW Rec",      0.574, 0.030, "w", True,  7),
    ("colortemp",    "Color Temp.",           "5600K",            0.730, 0.030, "w", True,  9),
    ("battery",      "Battery Remain",        "▮▮▮ 120min",       0.995, 0.030, "e", True,  11),
    ("iris",         "Iris Position",         "F1.6",             0.007, 0.100, "w", True,  40),
    ("nd",           "ND Filter Value",       "ND1/64",           0.085, 0.100, "w", True,  2),
    ("focus_pos",    "Focus Position",        "2.5m",             0.190, 0.100, "w", True,  4),
    ("focus_bar",    "Focus Position (bar)",  "1 1.5 2 3 4 5 7 10 15 20 30 ∞m", 0.320, 0.100, "w", True,  4),
    ("fps",          "Frame Rate / Interval", "000FPS",           0.760, 0.100, "w", True,  10),
    ("format",       "Rec Format",            "4096x2160",        0.995, 0.100, "e", True,  12),
    ("framerate",    "Rec Format (rate)",     "59.94P",           0.995, 0.170, "e", True,  13),
    ("codec",        "Rec Format (codec)",    "XAVC-I",           0.995, 0.240, "e", True,  14),
    ("gamma",        "Gamma",                 "STD1",             0.995, 0.310, "e", True,  15),
    ("extraw_fmt",   "Rec Format (EXT RAW)",  "EXT RAW 4K",       0.995, 0.380, "e", True,  16),
    ("tc_lock",      "Timecode Lock",         "EXT-LK",           0.995, 0.450, "e", True,  17),
    ("wifi",         "Wi-Fi Condition",       "Wi-Fi",            0.995, 0.520, "e", True,  18),
    ("gps",          "GPS",                   "GPS",              0.912, 0.170, "e", False, 19),
    ("zoom_pos",     "Zoom Position",         "Z 24",             0.007, 0.170, "w", True,  39),
    ("steadyshot",   "SteadyShot",            "((•))",            0.007, 0.240, "w", True,  37),
    ("focus_mode",   "Focus Mode",            "MF",               0.007, 0.310, "w", True,  36),
    ("auto_shutter", "Auto Shutter",          "A.Sht",            0.007, 0.375, "w", True,  35),
    ("agc",          "AGC",                   "AGC ON",           0.007, 0.440, "w", True,  34),
    ("auto_nd",      "Auto ND Filter",        "A.ND",             0.007, 0.505, "w", True,  33),
    ("auto_iris",    "Auto Iris",             "A.Iris",           0.007, 0.570, "w", True,  32),
    ("ae_mode",      "AE Mode / Level",       "AE +0.00",         0.007, 0.635, "w", True,  31),
    ("wb_mode",      "White Balance Mode",    "ATW",              0.007, 0.700, "w", True,  30),
    ("rec_control",  "SDI/HDMI Rec Control",  "RecCtrl STOP",     0.007, 0.765, "w", True,  29),
    ("media_util",   "Media Status",          "SD  🔒  ◎",        0.007, 0.830, "w", True,  28),
    ("clip_name",    "Clip Name",             "A001C001_1234567A", 0.500, 0.860, "c", True,  25),
    ("timecode",     "Timecode",              "TCG 00:00:00:00",  0.007, 0.948, "w", True,  27),
    ("audio_meter",  "Audio Level Meter",     "Ch1 ▮▮▮▮▮▮▯▯▯▯▯▯\nCh2 ▮▮▮▮▮▮▮▯▯▯▯▯", 0.275, 0.948, "w", True,  24),
    ("level_gauge",  "Level Gauge",           "━━━●━━━",         0.560, 0.948, "w", True,  23),
    ("media_ab",     "Media Status (A/B)",    "A 000min  B 000min", 0.995, 0.948, "e", True,  22),
    ("signal_mon",   "Video Signal Monitor",  "▁▂▃▅▇▆▄▂▁\nLUT 709", 0.995, 0.700, "e", True,  21),
    ("focus_assist", "Focus Assist Indicator", "▭",               0.500, 0.500, "c", False, 20),
    ("focus_area_marker", "Focus Area Marker", "┌ ┐\n└ ┘",   0.500, 0.640, "c", False, 0),
    ("center_marker", "Center Marker",        "┼",                0.500, 0.500, "c", False, 0),
]
MONITOR_ASPECT = 434 / 242
MONITOR_DEFAULT_OFF = {"gps", "focus_assist", "center_marker"}
# Elements connected to the file: key -> position in ALL 00175. The first 42 values of 00175 are the switches of VF > Display On/Off in the order of the
# menu (without Setting): 0 = shown, 1 = hidden; some menu items hold more than one value, so the positions follow the menu order only roughly. Seen so far (rounds 78, 79): the elements below; the others are a preview only.
MONITOR_FLAGS = {"shutter": 0, "nd": 1, "gain": 2, "recmode": 3, "colortemp": 4, "fps": 5, "battery": 6, "timecode": 7, "audio_meter": 10, "media_ab": 11, "media_util": 11,
                 "focus_pos": 12, "focus_bar": 12, "iris": 13, "zoom_pos": 14, "steadyshot": 16, "focus_mode": 17, "auto_shutter": 20, "agc": 21, "auto_iris": 22, "ae_mode": 23, "wb_mode": 24,
                 "format": 27, "framerate": 27, "codec": 27, "wifi": 28, "gamma": 30, "tc_lock": 31, "clip_name": 33, "gps": 39, "auto_nd": 55, "rec_control": 25, "level_gauge": 8, "focus_assist": 35,
                 "focus_area_marker": 37, "signal_mon": 38, "extraw_rec": 3, "extraw_fmt": 27}
MONITOR_FLAG_OFF = {"focus_pos": 2, "focus_bar": 2, "zoom_pos": 2, "gps": 0, "signal_mon": 0}      # three-state items (Meter / Feet / Off) hold 2 when switched off, the others 1
DISPLAY_FLAGS_ID = "00175"
MONITOR_FLAG_ALSO = {"focus_area_marker": (36,)}      # further positions that always get the same value as the main one (Focus Area Marker: 37 and 36)
MONITOR_REQUIRES = {"focus_area_marker": "focus_assist"}      # element -> element that must be on (otherwise the camera greys the item out)
MONITOR_FIELDS = {"center_marker": ("00075", 0)}      # elements whose switch is not in 00175: key -> (ID, field); 1 = shown, 0 = hidden (VF > Marker > Center Marker)
MONITOR_FLAG_ON = {"gps": 1, "signal_mon": 1}      # the value of an element that is shown, where it is not 0 (GPS: 1 = shown)


# VF > Marker as it is drawn in the preview: the IDs it reads, the colours of Marker Color (00510) and the picture ratios of Aspect Select (00082)
MARKER_IDS = ("00074", "00075", "00078", "00079", "00080", "00081", "00082", "00083", "00084", "00085", "00245", "00323", "00324", "00325", "00326", "00327", "00360", "00510")
MARKER_COLORS = {"0": "#ffffff", "1": "#ffe600", "2": "#00e5ff", "3": "#00e000", "4": "#ff00ff", "5": "#ff2020", "6": "#3050ff"}
MARKER_ASPECTS = {"0": 4 / 3, "6": 1.66, "7": 1.85, "8": 2.35, "9": 2.4}
USER_BOX_GRID = (960, 540)      # units of User Box width / height (distance from the centre to the edge, manual) and position; the ranges fit a 960 x 540 grid; sign of the positions assumed: right / down


class MonitorPreview(tk.Canvas):
    """Draws the example picture of the camera monitor; ``visible`` maps element keys to True / False (not stored in any file yet)."""

    def __init__(self, master, width: int, bg: str, visible: dict):
        super().__init__(master, width=width, height=round(width / MONITOR_ASPECT), background=bg, highlightthickness=0)
        self.visible = visible
        self.markers = None     # state of VF > Marker (see App._marker_state); None = no such rows in the file
        self._family = tkfont.nametofont("TkFixedFont").actual("family")
        self.redraw()

    def set_visible(self, key: str, on: bool):
        self.visible[key] = bool(on)
        self.redraw()

    def redraw(self):
        self.delete("all")
        pw, ph = int(self.cget("width")), int(self.cget("height"))
        self.create_rectangle(1, 1, pw - 1, ph - 1, fill="#d8d8d8", outline="#222222", width=2)
        size = max(6, pw // 52)
        font = (self._family, -size)
        pad = max(1, size // 5)
        self._draw_markers(pw, ph)
        for key, _label, text, x, y, anchor, boxed, _number in MONITOR_ELEMENTS:
            if not self.visible.get(key) or (key in MONITOR_REQUIRES and not self.visible.get(MONITOR_REQUIRES[key])):
                continue
            item = self.create_text(x * pw, y * ph, text=text, anchor={"w": "w", "e": "e", "c": "center"}[anchor], font=font, fill="#111111", justify="left")
            if boxed:
                x0, y0, x1, y1 = self.bbox(item)
                self.tag_lower(self.create_rectangle(x0 - pad, y0 - pad, x1 + pad, y1 + pad, fill="#f3f3f3", outline="#555555"), item)
        marks = self.markers
        if self.visible.get("center_marker") and (marks is None or marks["on"]):
            cx, cy = pw / 2, ph / 2
            arm = max(6, pw // 60)
            color = marks["color"] if marks else "#444444"
            for line in ((cx - arm, cy, cx + arm, cy), (cx, cy - arm, cx, cy + arm)):
                self._stroke(self.create_line, line, color)

    def _stroke(self, make, coords, color):
        """A line / rectangle in the marker colour with a dark edge, so that it can be seen on the light example picture."""
        thick = max(1, int(self.cget("width")) // 400)
        colour_option = "fill" if make == self.create_line else "outline"
        make(*coords, width=thick + 2, **{colour_option: "#202020"})
        make(*coords, width=thick, **{colour_option: color})

    def _frame(self, pw: int, ph: int, ratio: float) -> tuple[float, float, float, float]:
        """The rectangle of the given picture ratio, centred in the picture (letterbox or pillarbox)."""
        w, h = (pw, pw / ratio) if ratio > pw / ph else (ph * ratio, ph)
        return (pw - w) / 2, (ph - h) / 2, (pw + w) / 2, (ph + h) / 2

    def _draw_markers(self, pw: int, ph: int):
        """Safety zone, aspect marker / mask, user box and 100 % marker of VF > Marker (assumptions are marked in the info text of the panel)."""
        m = self.markers
        if not m or not m["on"]:
            return
        color = m["color"]
        rect = lambda box: self._stroke(self.create_rectangle, box, color)
        if m["aspect"]:
            x0, y0, x1, y1 = self._frame(pw, ph, m["aspect"])
            if m["aspect_style"] == "mask":
                stipple = ("gray12", "gray25", "gray50", "gray75", "")[min(4, m["mask"] // 3)]
                for box in ((0, 0, pw, y0), (0, y1, pw, ph), (0, y0, x0, y1), (x1, y0, pw, y1)):
                    if box[2] - box[0] > 0.5 and box[3] - box[1] > 0.5:
                        self.create_rectangle(*box, fill="#000000", outline="", stipple=stipple)
            rect((x0, y0, x1, y1))
            if m["aspect_safety"]:
                k = m["aspect_safety"]
                cx, cy, w, h = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) * k, (y1 - y0) * k
                rect((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
        if m["safety"]:
            k = m["safety"]
            rect((pw * (1 - k) / 2, ph * (1 - k) / 2, pw * (1 + k) / 2, ph * (1 + k) / 2))
        if m["full"]:
            rect((3, 3, pw - 3, ph - 3))
        if m["user_box"]:
            w, h, dx, dy = m["user_box"]
            gx, gy = USER_BOX_GRID
            cx, cy = pw / 2 + dx / gx * pw, ph / 2 + dy / gy * ph
            rect((cx - w / gx * pw, cy - h / gy * ph, cx + w / gx * pw, cy + h / gy * ph))      # width / height = distance from the centre to the edge (manual)


class RowLabel(tk.Frame):
    """Name of a parameter row: the decoded text and, in grey and in brackets behind it, the ID."""

    def __init__(self, master, name: str, ident: str, bg: str, fg: str, font, wraplength: int):
        super().__init__(master, bg=bg)
        self.name = tk.Label(self, text=name, anchor="w", justify="left", wraplength=wraplength, bg=bg, fg=fg, font=font)
        self.name.pack(side="left")
        self.ident = tk.Label(self, text=ident, bg=bg, fg=RAW_COLOR, font=font)
        if ident:
            self.ident.pack(side="left", padx=(6, 0))

    def configure(self, cnf=None, **kw):
        if "fg" in kw:
            self.name.configure(fg=kw.pop("fg"))
        if kw:
            super().configure(**kw)

    config = configure

    def cget(self, key):
        if key == "text":
            return (self.name.cget("text") + " " + self.ident.cget("text")).strip()
        return super().cget(key)


class ModelDialog(ctk.CTkToplevel):
    """Asks which camera a new file is for. `result` = model name or None."""

    def __init__(self, app, invisible: bool = False):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.result = None
        self.title(tr("New"))
        make_transient(self, app)
        ctk.CTkLabel(self, text=tr("Which camera is the new file for?")).pack(padx=24, pady=(18, 10))
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(padx=24, pady=(0, 6))
        for label, model, help_text in (("FS7 (Mk1)", "PXW-FS7", tr("Starts a new file for the FS7 (Mk1).")), ("FS7 Mk2", "PXW-FS7M2", tr("Starts a new file for the FS7 Mk2."))):
            button = ctk.CTkButton(row, text=label, width=130, command=lambda m=model: self._pick(m))
            button.pack(side="left", padx=6)
            Tooltip(button, help_text, delay=HELP_DELAY)
        ctk.CTkLabel(self, text=tr("Starts from the camera's factory values (FS7: with the program's own recording format and area)."), text_color="gray").pack(padx=24, pady=(0, 6))
        cancel = ctk.CTkButton(self, text=tr("Cancel"), width=app._tr_width("Cancel", 100), fg_color="gray40", hover_color="gray30", command=self.destroy)
        cancel.pack(pady=(0, 16))
        Tooltip(cancel, tr("Closes the window without creating a file."), delay=HELP_DELAY)

    def _pick(self, model: str):
        self.result = model
        self.destroy()


def frame_rate_text(num: int, den: int) -> str:
    """59.94, 29.97, 25 ... from numerator and denominator of the frame rate (60000/1001, 25/1)."""
    if den <= 0:
        return ""
    return f"{num / den:.2f}".rstrip("0").rstrip(".")


def peek_file(path, stat=None) -> dict:
    """The few facts the file dialog shows about a SCENE / ALL / USER file, read without parsing the whole file (about a tenth of the time of ``SceneFile.load``).
    Language independent: codes stay codes (the dialog turns them into words). Never raises; ``ok`` is False with ``error`` for a file that is no SCENE / ALL / USER file."""
    info = {"ok": False, "error": "", "kind": Path(path).suffix.lstrip(".").upper(), "name": "", "model": "", "checksum_ok": None,
            "area": None, "mode": None, "codec": None, "format": "", "slots": [], "size": 0, "mtime": 0.0}
    try:
        stat = stat or os.stat(path)
        info["size"], info["mtime"] = stat.st_size, stat.st_mtime
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        info["error"] = exc.strerror or str(exc)
        return info
    if len(data) > MAX_FILE_BYTES:
        info["error"] = "too large"
        return info
    text = data.decode("latin-1").replace("\r\n", "\n")
    lines = text.split("\n")
    if len(lines) < 5 or not MAGIC_PATTERN.fullmatch(lines[1]) or len(lines[2]) > MAX_NAME_CHARS or not MODEL_PATTERN.fullmatch(lines[3].strip()):
        info["error"] = "not a SCENE file"
        return info
    info["name"], info["model"] = lines[2].rstrip("^"), lines[3].strip()
    info["checksum_ok"] = lines[0].strip().lower() == SceneFile._checksum(text.split("\n", 1)[1])
    wanted = {"00150": None, "00159": None, "00418": None}
    for line in lines[4:] if info["kind"] == "ALL" else ():      # the IDs of a SCENE file mean something else
        key = line[:5]
        if key in wanted and line[5:6] == "=":
            wanted[key] = line[6:].split(",")
    if info["kind"] == "USER":      # menu item numbers of the 20 slots (None = empty slot)
        slots: list = [None] * USER_SLOTS
        for line in lines[4:4 + USER_SLOTS]:
            key = line[:5]
            if key.isdigit() and 1 <= int(key) <= USER_SLOTS and line[5:6] == "=":
                code = line[6:].split(",")[0].strip()
                if code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE:
                    slots[int(key) - 1] = int(code) - USER_MENU_BASE
        info["slots"] = slots
    pick = lambda fields, i: fields[i].strip() if fields and len(fields) > i else None
    info["area"], info["mode"], info["codec"] = pick(wanted["00159"], 0), pick(wanted["00418"], 0), pick(wanted["00150"], 16)
    f = wanted["00150"]
    if f and len(f) > 4:
        try:
            width, height, den, num, scan = (int(f[i]) for i in range(5))
            info["format"] = f"{width}\u00d7{height} {frame_rate_text(num, den)}{'i' if scan == 0 else 'p'}"
        except ValueError:
            pass
    info["ok"] = True
    return info


class PeekCache:
    """path -> (stamp, info). A changed file (time or size) is read again. Lives as long as the file dialog."""

    def __init__(self):
        self.data: dict = {}

    @staticmethod
    def stamp(path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def get(self, path):
        entry = self.data.get(path)
        if entry and entry[0] is not None and entry[0] == self.stamp(path):
            return entry[1]
        return None


class FolderPeeker(threading.Thread):
    """Reads the facts of the files of a folder in the background. Tk is not thread safe: the thread only fills the cache and puts the path into
    ``results``; the dialog polls the queue. ``submit(..., urgent=True)`` puts files in front (the selected one)."""

    def __init__(self, cache: PeekCache):
        super().__init__(daemon=True)
        self.cache, self.results = cache, queue.Queue()
        self._jobs: collections.deque = collections.deque()
        self._cond = threading.Condition()
        self._quit = False

    def submit(self, paths, urgent: bool = False):
        with self._cond:
            if urgent:
                self._jobs.extendleft(reversed(list(paths)))
            else:
                self._jobs.extend(paths)
            self._cond.notify()

    def clear(self):
        with self._cond:
            self._jobs.clear()

    def stop(self):
        with self._cond:
            self._quit = True
            self._jobs.clear()
            self._cond.notify()

    def run(self):
        while True:
            with self._cond:
                while not self._jobs and not self._quit:
                    self._cond.wait()
                if self._quit:
                    return
                path = self._jobs.popleft()
            if self.cache.get(path) is None:
                stamp = PeekCache.stamp(path)
                self.cache.data[path] = (stamp, peek_file(path))
            self.results.put(path)


def is_hidden_name(name: str) -> bool:
    return name.startswith((".", "$")) or name.lower() == "system volume information"


def natural_key(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name.lower())]


def drive_roots() -> list[str]:
    """Drives of the computer (Windows: from the drive bitmask, which never waits for a card reader); elsewhere the root and the home folder."""
    if os.name == "nt":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        return [f"{chr(65 + i)}:\\" for i in range(26) if mask & (1 << i)]
    return ["/", str(Path.home())]


class FileOpenDialog(ctk.CTkToplevel):
    """Own "open file" dialog: folder list on the right, and where the Windows dialog has the Quick Access, a card with the facts of the marked
    file (File ID, area, shooting mode, codec, format). The facts are read by a background thread (`FolderPeeker`) and kept in a `PeekCache`
    while the dialog is open. `result` = chosen path or ""."""

    def __init__(self, app, title: str, initialdir, filetypes, invisible: bool = False):
        super().__init__(app)
        apply_window_icon(self)
        if invisible:
            self.attributes("-alpha", 0)
        self.app, self.result = app, ""
        self.title(title)
        make_transient(self, app)
        sc = app._sc
        scale = ctk.ScalingTracker.get_window_scaling(self)
        self._closed = False
        self.minsize(640, 380)      # (customtkinter scales the size of its own windows itself: unscaled units)
        saved = restore_window(load_settings().get("open_dialog"), (app.winfo_vrootx(), app.winfo_vrooty(), app.winfo_vrootwidth(), app.winfo_vrootheight()), scale)
        width, height = (saved["width"], saved["height"]) if saved else (900, 560)
        if saved and saved["x"] is not None:
            self.geometry(f"{width}x{height}+{saved['x']}+{saved['y']}")
        else:      # centred over the program window
            x = app.winfo_rootx() + (app.winfo_width() - round(width * scale)) // 2
            y = app.winfo_rooty() + (app.winfo_height() - round(height * scale)) // 2
            self.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")
        colors = app._c
        self._types = [(label, patterns.split()) for label, patterns in filetypes]
        self._folder = Path.home()
        self._history: list[Path] = []      # folders left behind, newest last (the back button)
        self._forward: list[Path] = []      # folders left by going back (the forward button); a new way clears them
        self._started = False
        self._entries: list[tuple[str, bool]] = []
        self._dir_cache: dict[Path, list[Path]] = {}
        self._codec_names = self._load_codec_names()
        self.cache = PeekCache()
        self.peeker = FolderPeeker(self.cache)
        self.peeker.start()
        self._poll_id = None
        self._selected: str = ""

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        # left: facts of the marked file
        left = ctk.CTkFrame(self, fg_color="transparent")
        left.grid(row=0, column=0, sticky="ns", padx=(sc(10), 0), pady=sc(10))
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        card = ctk.CTkFrame(left, corner_radius=10, fg_color=colors["card"], border_width=1, border_color=colors["card_border"])
        card.grid(row=1, column=0, sticky="ew")
        font = colors["font"]
        # folder tree: the chain of folders down to the current one and the folders inside it; one click goes there
        tree = ctk.CTkFrame(left, fg_color="transparent")
        tree.grid(row=0, column=0, sticky="nsew", pady=(0, sc(8)))
        tree.grid_rowconfigure(0, weight=1)
        tree.grid_columnconfigure(0, weight=1)
        self.tree = tk.Listbox(tree, width=1, activestyle="none", exportselection=False, bg=colors["entry"], fg=colors["text"], font=font, relief="flat",
                               highlightthickness=sc(1), highlightbackground=colors["border"], highlightcolor=colors["focus"],
                               selectbackground=colors["focus"], selectforeground="#ffffff")
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll = ctk.CTkScrollbar(tree, command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self._tree_paths: list[Path] = []
        self.tree.bind("<<ListboxSelect>>", lambda _e: self._on_tree_select())
        ctk.CTkLabel(card, text=tr("Preview"), font=ctk.CTkFont(weight="bold"), text_color=colors["accent"], anchor="w").grid(row=0, column=0, columnspan=2, sticky="w", padx=sc(12), pady=(sc(10), sc(6)))
        rows = (("name", "File ID"), ("file", "File"), ("kind", "Type"), ("model", "Model"), ("checksum", "Checksum"), ("modified", "Modified"))      # the same for every file type
        extra_rows = (("area", "Area"), ("mode", "Shooting Mode"), ("codec", "Codec"), ("format", "Format"))      # ALL files only
        # the value column is as wide as the longest content that can occur, so the values keep a fixed distance to the captions
        widest = ["n" * 16, "0000-00-00 00:00", "3840×2160 119.88p", "PXW-FS7M2", tr("NTSC Area"), tr("PAL Area"), tr("Custom"), tr("Cine EI"), tr("Does not match"), "SCENE"]
        widest += list(self._codec_names.values())
        widest.append("n" * 26)      # long file names are cut in the middle to this width, so the card never grows with the name
        value_width = max(font.measure(text) for text in widest)
        caption_width = max(font.measure(tr(label)) for _key, label in rows + extra_rows) + sc(26)
        # below the common rows: a block of fixed height (ALL: area, mode, codec, format; USER: the first slots; others: the note), so the card never changes its size
        self._extra = tk.Frame(card, bg=colors["card"])
        self._extra.grid(row=len(rows) + 1, column=0, columnspan=2, sticky="nw", padx=(sc(3), 0), pady=(0, sc(10)))      # clear of the rounded border of the card (the rows inside move back by the same amount)
        self._dx = sc(3)
        card.grid_columnconfigure(0, minsize=caption_width)
        self._extra.grid_columnconfigure(0, minsize=caption_width - self._dx)
        for holder in (card, self._extra):
            holder.grid_columnconfigure(1, minsize=value_width + sc(12))
        self._fields: dict[str, tk.Label] = {}
        self._captions: dict[str, tk.Label] = {}
        for holder, group, first in ((card, rows, 1), (self._extra, extra_rows, 0)):
            for row, (key, label) in enumerate(group, first):
                caption = tk.Label(holder, text=tr(label), anchor="w", bg=colors["card"], fg="#8a8a8a", font=font)
                caption.grid(row=row, column=0, sticky="w", padx=(sc(12) - (self._dx if holder is self._extra else 0), 0), pady=sc(2))
                value = tk.Label(holder, text="", anchor="w", justify="left", bg=colors["card"], fg=colors["text"], font=font)
                value.grid(row=row, column=1, sticky="w", padx=(0, sc(12)), pady=sc(2))
                self._fields[key] = value
                self._captions[key] = caption
        self._slot_rows: list[tuple[tk.Label, tk.Label]] = []      # user menu files: the first slots
        for n in range(1, USER_PREVIEW_SLOTS + 1):
            caption = tk.Label(self._extra, text=tr("Slot {number}").format(number=n), anchor="w", bg=colors["card"], fg="#8a8a8a", font=font)
            value = tk.Label(self._extra, text="", anchor="w", justify="left", bg=colors["card"], fg=colors["text"], font=font)
            self._slot_rows.append((caption, value))
        small = tkfont.Font(font=font)
        small.configure(size=int(small.cget("size") * 0.9) if small.cget("size") > 0 else int(small.cget("size") * 1.1))      # smaller: the dots must not make the card higher
        self._dots_font = small
        self._slot_more = tk.Label(self._extra, text="⋮", anchor="w", bg=colors["card"], fg=colors["text"], font=small, pady=0, bd=0)      # three dots one above the other
        self._value_width = value_width
        self._fit_width = value_width - sc(8)      # text width that fits into the value column (the labels have a small inner margin)
        self._font = font
        self._status = tk.Label(self._extra, text="", anchor="nw", justify="left", bg=colors["card"], fg="#8a8a8a", font=font,
                                wraplength=value_width + caption_width - sc(12))
        self._extra_mode = ""
        self._fix_extra_height()

        # right: path bar, list, file name
        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=sc(10), pady=sc(10))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(right, fg_color="transparent")
        bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, sc(6)))
        bar.grid_columnconfigure(4, weight=1)
        self.back_button = ctk.CTkButton(bar, text="\u2190", width=sc(34), command=self.go_back, state="disabled")      # to the folder visited before
        self.back_button.grid(row=0, column=0, padx=(0, sc(6)))
        self.forward_button = ctk.CTkButton(bar, text="\u2192", width=sc(34), command=self.go_forward, state="disabled")      # undoes a step back
        self.forward_button.grid(row=0, column=1, padx=(0, sc(6)))
        self.up_button = ctk.CTkButton(bar, text="\u2191", width=sc(34), command=self.go_up)
        self.up_button.grid(row=0, column=2, padx=(0, sc(6)))
        self._nav_tips = [Tooltip(self.back_button, tr("Back to the previous folder")), Tooltip(self.forward_button, tr("Forward to the next folder")), Tooltip(self.up_button, tr("Up one folder"))]
        self.drive_var = tk.StringVar()
        drives = drive_roots()
        self.drive_menu = ctk.CTkOptionMenu(bar, values=drives, variable=self.drive_var, dynamic_resizing=False,
                                          width=round(max(font.measure(d) for d in drives) / scale) + 38,      # as wide as the longest entry plus the arrow (customtkinter scales the width itself)
                                          command=lambda d: self.navigate(Path(d)))
        self.drive_menu._dropdown_menu.configure(min_character_width=0)      # customtkinter pads every entry of the list to 18 characters: a drive letter needs 3
        self.drive_menu.grid(row=0, column=3, padx=(0, sc(6)))
        self.path_var = tk.StringVar()
        self.path_entry = ctk.CTkEntry(bar, textvariable=self.path_var)
        self.path_entry.grid(row=0, column=4, sticky="ew")
        Tooltip(self.path_entry, tr("The folder that is shown. Type a path and press Enter to go there."), delay=HELP_DELAY)
        Tooltip(self.drive_menu, tr("Switches to another drive."), delay=HELP_DELAY)
        self.path_entry.bind("<Return>", lambda _e: self.navigate(Path(self.path_var.get().strip().strip('"')), fallback=True))
        self.listbox = tk.Listbox(right, activestyle="none", exportselection=False, bg=colors["entry"], fg=colors["text"], font=colors["font"], relief="flat",
                                  highlightthickness=sc(1), highlightbackground=colors["border"], highlightcolor=colors["focus"],
                                  selectbackground=colors["focus"], selectforeground="#ffffff")
        self.listbox.grid(row=1, column=0, sticky="nsew")
        scroll = ctk.CTkScrollbar(right, command=self.listbox.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._on_select())
        self.listbox.bind("<Double-Button-1>", lambda _e: self.accept())
        self.listbox.bind("<Return>", lambda _e: self.accept())
        self.listbox.bind("<BackSpace>", lambda _e: self.go_up())
        low = ctk.CTkFrame(right, fg_color="transparent")
        low.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(sc(8), 0))
        low.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(low, text=tr("File name:")).grid(row=0, column=0, sticky="w", padx=(0, sc(8)))
        self.name_var = tk.StringVar(value=NO_NAME)
        self.name_entry = ctk.CTkEntry(low, textvariable=self.name_var)
        self.name_entry.bind("<FocusIn>", lambda _e: self.name_var.get() == NO_NAME and self.name_var.set(""), add="+")      # typing starts on an empty field
        self.name_entry.bind("<FocusOut>", lambda _e: not self.name_var.get().strip() and self.name_var.set(NO_NAME), add="+")
        self.name_entry.grid(row=0, column=1, sticky="ew")
        Tooltip(self.name_entry, tr("The name of the file to open. A name that you type works, too."), delay=HELP_DELAY)
        self.name_entry.bind("<Return>", lambda _e: self.accept(typed=True))
        labels = [label for label, _p in self._types]
        self.type_var = tk.StringVar(value=labels[0])
        self.type_menu = ctk.CTkOptionMenu(low, values=labels, variable=self.type_var, command=lambda _v: self.navigate(self._folder), dynamic_resizing=False,
                                          width=round(max(colors["font"].measure(label) for label in labels) / scale) + 50)      # as wide as its longest text (customtkinter scales the width itself); the file name gets the rest
        self.type_menu.grid(row=0, column=2, padx=(sc(8), 0))
        Tooltip(self.type_menu, tr("Which kinds of files the list shows."), delay=HELP_DELAY)
        buttons = ctk.CTkFrame(low, fg_color="transparent")
        buttons.grid(row=1, column=0, columnspan=3, sticky="e", pady=(sc(10), 0))
        open_button = ctk.CTkButton(buttons, text=tr("Open"), width=app._tr_width("Open", 100), command=self.accept)
        open_button.pack(side="left", padx=(0, sc(8)))
        Tooltip(open_button, tr("Opens the marked file."), delay=HELP_DELAY)
        cancel_button = ctk.CTkButton(buttons, text=tr("Cancel"), width=app._tr_width("Cancel", 100), fg_color="gray40", hover_color="gray30", command=self.destroy)
        cancel_button.pack(side="left")
        Tooltip(cancel_button, tr("Closes the window without opening a file."), delay=HELP_DELAY)
        self.bind("<Escape>", lambda _e: self.destroy())

        start = Path(initialdir) if initialdir else Path.home()
        self.navigate(start if start.is_dir() else Path.home(), fallback=True)
        self._poll_id = self.after(40, self._poll)
        self.after(120, self.listbox.focus_set)

    # -- data ---------------------------------------------------------------- #
    @staticmethod
    def _load_codec_names() -> dict[str, str]:
        names: dict[str, str] = {}
        try:
            for selector in load_param_db("all").get("00150", {}).get("widget", {}).get("selectors", []):
                if selector.get("label") == tr("Codec") or selector.get("on_pick"):
                    for option in selector.get("options", []):
                        names[option["values"]["16"]] = option["label"]
        except (KeyError, TypeError, AttributeError):
            pass
        return names

    def _patterns(self) -> list[str]:
        label = self.type_var.get()
        for lab, patterns in self._types:
            if lab == label:
                return patterns
        return ["*.*"]

    def navigate(self, folder: Path, fallback: bool = False, going_back: bool = False):
        """Show a folder. A name that is no folder: with ``fallback`` (typed path) the file is selected if it exists, otherwise nothing changes."""
        folder = Path(folder)
        if not folder.is_dir():
            if fallback and folder.is_file():
                self.navigate(folder.parent)
                self.select_name(folder.name)
            return
        try:
            with os.scandir(folder) as scan:
                found = [(e.name, e.is_dir()) for e in scan if not is_hidden_name(e.name)]
        except OSError as exc:
            self._status.configure(text=exc.strerror or str(exc))
            return
        if self._started and folder != self._folder and not going_back:
            self._history.append(self._folder)
            del self._history[:-50]
            self._forward.clear()
        self._started = True
        self._folder = folder
        self.back_button.configure(state="normal" if self._history else "disabled")
        self.forward_button.configure(state="normal" if self._forward else "disabled")
        self._dir_cache.pop(folder, None)      # the folder we enter is read afresh
        self.path_var.set(str(folder))
        drive = folder.drive + "\\" if folder.drive else ""
        if drive in self.drive_menu.cget("values"):
            self.drive_var.set(drive)
        patterns = [pat.lower() for pat in self._patterns()]
        import fnmatch
        shown = [(n, d) for n, d in found if d or any(fnmatch.fnmatch(n.lower(), pat) for pat in patterns)]
        shown.sort(key=lambda e: (not e[1], natural_key(e[0])))
        self._entries = shown
        self.listbox.delete(0, "end")
        for name, is_dir in shown:
            self.listbox.insert("end", ("\u25b8 " + name) if is_dir else name)
        self.peeker.clear()
        self.peeker.submit(str(folder / n) for n, d in shown if not d and n.lower().endswith(tuple(KIND_OF_EXT)))
        self._selected = ""
        self.name_var.set(NO_NAME)
        self._show_card(None)
        self._status.configure(text="")
        self._fill_tree()

    def _subdirs(self, folder: Path) -> list[Path]:
        """Visible sub folders of a folder (natural order); empty when it cannot be read. Remembered while the dialog is open."""
        if folder not in self._dir_cache:
            try:
                with os.scandir(folder) as scan:
                    names = [e.name for e in scan if not is_hidden_name(e.name) and e.is_dir()]
            except OSError:
                names = []
            self._dir_cache[folder] = [folder / n for n in sorted(names, key=natural_key)]
        return self._dir_cache[folder]

    def _fill_tree(self):
        """Folder tree like the explorer: the chain from the drive down to the current folder is opened, each level lists its folders."""
        chain = [self._folder]
        while chain[-1].parent != chain[-1]:
            chain.append(chain[-1].parent)
        chain.reverse()
        self.tree.delete(0, "end")
        self._tree_paths = []

        def add(path: Path, depth: int, opened: bool):
            self.tree.insert("end", "  " * depth + ("▾ " if opened else "▸ ") + (path.name or str(path)))
            self._tree_paths.append(path)

        def walk(depth: int):
            subs = list(self._subdirs(chain[depth]))
            nxt = chain[depth + 1] if depth + 1 < len(chain) else None
            if nxt is not None and nxt not in subs:
                subs.append(nxt)         # a hidden folder we are in stays visible
            for sub in subs:
                add(sub, depth + 1, sub == nxt)
                if sub == nxt:
                    walk(depth + 1)

        add(chain[0], 0, True)
        walk(0)
        current = self._tree_paths.index(self._folder)
        self.tree.selection_clear(0, "end")
        self.tree.selection_set(current)
        self.tree.see(current)

    def _on_tree_select(self):
        chosen = self.tree.curselection()
        if chosen and self._tree_paths[chosen[0]] != self._folder:
            self.navigate(self._tree_paths[chosen[0]])

    def go_back(self):
        """Back to the folder that was shown before; every press goes one step further back."""
        while self._history:
            folder = self._history.pop()
            if folder.is_dir() and folder != self._folder:
                self._forward.append(self._folder)
                self.navigate(folder, going_back=True)
                return
        self.back_button.configure(state="disabled")

    def go_forward(self):
        """Undoes a step back."""
        while self._forward:
            folder = self._forward.pop()
            if folder.is_dir() and folder != self._folder:
                self._history.append(self._folder)
                self.navigate(folder, going_back=True)
                return
        self.forward_button.configure(state="disabled")

    def go_up(self):
        parent = self._folder.parent
        if parent != self._folder:
            came_from = self._folder.name
            self.navigate(parent)
            self.select_name(came_from)

    def select_name(self, name: str):
        for index, (n, _d) in enumerate(self._entries):
            if n.lower() == name.lower():
                self.listbox.selection_clear(0, "end")
                self.listbox.selection_set(index)
                self.listbox.see(index)
                self._on_select()
                return

    def _on_select(self):
        chosen = self.listbox.curselection()
        if not chosen:
            return
        name, is_dir = self._entries[chosen[0]]
        if is_dir:
            self._selected = ""
            self.name_var.set(NO_NAME)      # no file marked: the name of the file before must not stay
            self._show_card(None)
            return
        self.name_var.set(name)
        self._selected = str(self._folder / name)
        self.peeker.submit([self._selected], urgent=True)
        self._show_card(self._selected)

    def _poll(self):
        """Takes the paths the thread has finished; the card is refreshed when it is the marked file."""
        refresh = False
        try:
            while True:
                path = self.peeker.results.get_nowait()
                refresh = refresh or path == self._selected
        except queue.Empty:
            pass
        if refresh:
            self._show_card(self._selected)
        self._poll_id = self.after(40, self._poll)

    # -- card ---------------------------------------------------------------- #
    def _show_card(self, path):
        for label in self._fields.values():
            label.configure(text="")
        self._layout_extra("note")
        if not path:
            self._status.configure(text=tr("Mark a file to see its details."))
            return
        info = self.cache.get(path)
        if info is None:
            self._fields["file"].configure(text=self._shorten_name(Path(path).name, self._fit_width))
            self._status.configure(text=tr("Reading…"))
            return
        self._fields["file"].configure(text=self._shorten_name(Path(path).name, self._fit_width))
        if not info["ok"]:
            self._status.configure(text=tr("Not a readable SCENE / ALL / USER file."))
            return
        dash = "\u2013"
        area = {"0": tr("NTSC Area"), "1": tr("PAL Area")}.get(info["area"] or "", dash)
        mode = {"0": tr("Custom"), "1": tr("Cine EI")}.get(info["mode"] or "", dash)
        codec = self._codec_names.get(info["codec"] or "", dash)
        checksum = {True: tr("OK"), False: tr("Does not match")}.get(info["checksum_ok"], dash)
        values = {"name": info["name"] or dash, "kind": info["kind"], "model": info["model"], "area": area, "mode": mode, "codec": codec,
                  "format": info["format"] or dash, "checksum": checksum, "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(info["mtime"]))}
        for key, text in values.items():
            self._fields[key].configure(text=text)
        if info["kind"] == "ALL":
            self._layout_extra("all")
        elif info["kind"] == "USER":
            self._layout_extra("user", info["slots"])
        else:
            self._status.configure(text=tr("SCENE files do not contain area, codec and format."))

    def _layout_extra(self, mode: str, slots: list = ()):
        """The block below the common rows. 'all': area / shooting mode / codec / format. 'user': the first slots (name, or 'ID number' when the item is not
        known, shortened with '...') and three dots when more slots are filled. 'note': only the note line (status)."""
        sc = self.app._sc
        self._extra_mode = mode
        for key in ("area", "mode", "codec", "format"):
            for widget in (self._captions[key], self._fields[key]):
                widget.grid() if mode == "all" else widget.grid_remove()
        if mode == "user":
            self._status.grid_remove()
        else:
            self._status.configure(text="")
            self._status.grid(row=10, column=0, columnspan=2, sticky="nw", padx=sc(12) - self._dx, pady=(sc(10), sc(10)))
        names = load_user_menu_names()
        for index, (caption, value) in enumerate(self._slot_rows):
            if mode != "user":
                caption.grid_remove()
                value.grid_remove()
                continue
            number = slots[index] if index < len(slots) else None
            text = "–" if number is None else names.get(str(number)) or tr("ID {number}").format(number=number)
            value.configure(text=self._shorten(text, self._fit_width))
            caption.grid(row=index, column=0, sticky="w", padx=(sc(12) - self._dx, 0), pady=0)      # tight, so that the block is no higher than the ALL rows
            value.grid(row=index, column=1, sticky="w", padx=(0, sc(12)), pady=0)
        if mode == "user" and any(number is not None for number in slots[USER_PREVIEW_SLOTS:]):
            self._slot_more.grid(row=USER_PREVIEW_SLOTS, column=1, sticky="w", padx=(0, sc(12)), pady=(0, sc(1)))
        else:
            self._slot_more.grid_remove()

    def _fix_extra_height(self):
        """Gives the block below the common rows the height of its highest variant (ALL rows, user slots, longest note), so that marking another
        file does not move anything: the card keeps its size."""
        height = width = 0
        notes = [tr("Mark a file to see its details."), tr("Reading…"), tr("Not a readable SCENE / ALL / USER file."), tr("SCENE files do not contain area, codec and format.")]
        for mode, texts in (("all", [""]), ("user", [""]), ("note", notes)):
            for note in texts:
                self._layout_extra(mode, [1] * USER_SLOTS)
                self._status.configure(text=note)
                self._extra.update_idletasks()
                height, width = max(height, self._extra.winfo_reqheight()), max(width, self._extra.winfo_reqwidth())
        self._layout_extra("note")
        self._extra.grid_propagate(False)
        self._extra.configure(height=height, width=width)

    def _shorten_name(self, name: str, width: int) -> str:
        """A file name that is too wide for the card: beginning, '...', and the end with the extension; the cut is made at the underscores where possible
        (001_DEFG_v18_color_bars_setting_off.USER -> 001_DEFG_v18_c..._setting_off.USER)."""
        measure = self._font.measure
        if measure(name) <= width:
            return name
        stem, ext = os.path.splitext(name)
        tails = [stem[i:] + ext for i in range(len(stem) - 1, 0, -1) if stem[i] == "_" and measure(stem[i:] + ext) <= width * 0.6]
        tail = tails[-1] if tails else stem[-6:] + ext
        while len(tail) > len(ext) + 1 and measure(tail + "...") > width * 0.65:
            tail = tail[1:]
        head = stem
        while head and measure(head + "..." + tail) > width:
            head = head[:-1]
        return head + "..." + tail

    def _shorten(self, text: str, width: int) -> str:
        if self._font.measure(text) <= width:
            return text
        while text and self._font.measure(text + "...") > width:
            text = text[:-1]
        return text.rstrip() + "..."

    # -- result -------------------------------------------------------------- #
    def accept(self, typed: bool = False):
        """Open the marked entry (folder: go in); with ``typed`` (Enter in the name field) the text decides."""
        chosen = self.listbox.curselection()
        if chosen and self._entries[chosen[0]][1] and (not typed or self.name_var.get().strip() in ("", NO_NAME)):      # Enter in the empty name field opens a marked folder, too
            self.navigate(self._folder / self._entries[chosen[0]][0])
            self.name_var.set(NO_NAME)
            return
        text = self.name_var.get().strip().strip('"')
        if not text or text == NO_NAME:
            self.bell()
            return
        path = Path(text) if Path(text).is_absolute() else self._folder / text
        if path.is_dir():
            self.navigate(path)
            self.name_var.set(NO_NAME)
        elif path.is_file():
            self.result = str(path)
            self.destroy()
        else:
            self.bell()

    def _remember_geometry(self):
        """Size and position for the next time (settings file, like the main window)."""
        try:
            if self.state() == "normal":
                state = window_settings(tk.Toplevel.wm_geometry(self), False, ctk.ScalingTracker.get_window_scaling(self))
                if state:
                    save_settings(open_dialog=state)
        except tk.TclError:
            pass

    def destroy(self):
        if not self._closed:
            self._closed = True
            self._remember_geometry()
        if self._poll_id is not None:
            with contextlib.suppress(tk.TclError, ValueError):
                self.after_cancel(self._poll_id)
            self._poll_id = None
        self.peeker.stop()
        super().destroy()


def flow_layout(items: list, available: int, container, gap: int = 6, right: tuple = (), fit_width: bool = True, pad: int = 0) -> bool:
    """Lay the controls of a row out like text: as many per line as fit into `available` pixels (physical), the rest goes to the next line.
    The controls are placed by coordinates (grid columns would be shared between the lines); the container gets the size of the result.
    `right` are controls that sit at the right end of the last line (or in a line of their own when they do not fit there).
    Nothing is touched when the result is the same as the last time (the layout runs for every step of a window drag)."""
    scale = container._get_widget_scaling()      # customtkinter scales the coordinates of place() itself
    x = y = line_height = widest = 0
    spots = []
    for widget in items:
        width, height = widget.winfo_reqwidth(), widget.winfo_reqheight()
        if x and x + width > available:
            y, x, line_height = y + line_height + 2, 0, 0
        spots.append((widget, pad + x, pad + y))
        x += width + gap
        line_height = max(line_height, height)
        widest = max(widest, x - gap)
    if right:
        need = sum(w.winfo_reqwidth() for w in right) + gap * (len(right) - 1)
        if x and x + need > available:
            y, x, line_height = y + line_height + 2, 0, 0
        edge = max(x, available - need)
        for widget in right:
            spots.append((widget, pad + edge, pad + y))
            edge += widget.winfo_reqwidth() + gap
            line_height = max(line_height, widget.winfo_reqheight())
        widest = max(widest, edge - gap)
    size = ((widest + 2 * pad) / scale if fit_width else None, (y + line_height + 2 * pad) / scale)
    signature = (tuple((id(w), px, py) for w, px, py in spots), size)
    if getattr(container, "_flow_signature", None) == signature:
        return False
    container._flow_signature = signature
    for widget, px, py in spots:
        widget.pack_forget()
        widget.grid_forget()
        widget.place(x=px / scale, y=py / scale)
    if fit_width:
        container.configure(width=size[0], height=size[1])
    else:
        container.configure(height=size[1])
    return True


class FlowRow:
    """Keeps the controls of a bar (type / name / model, search) in lines that fit the width of the window: whatever does not fit moves to the next line."""

    def __init__(self, container, items: list, right: tuple = ()):
        self.container, self.items, self.right = container, items, right
        self._width, self._again = None, None
        self.pad = round(4 * container._get_widget_scaling())
        container.bind("<Configure>", self.layout, add="+")
        self.layout(force=True)

    def layout(self, _event=None, force: bool = False):
        """(Also when only the height changed: the sizes of the controls may not have been final at the first layout. `flow_layout` does nothing when the
        result is the same.)"""
        width = self.container.winfo_width()
        if not force and width <= 1:
            return
        self._width = width
        changed = flow_layout(self.items, (width if width > 1 else 10 ** 6) - 2 * self.pad, self.container, gap=round(10 * self.container._get_widget_scaling()),
                              right=self.right, fit_width=False, pad=self.pad)
        if changed:      # the sizes of the controls settle a moment later (text, fonts): look again once; it stops as soon as nothing changes
            if self._again is not None:
                with contextlib.suppress(tk.TclError, ValueError):
                    self.container.after_cancel(self._again)
            with contextlib.suppress(tk.TclError, RuntimeError):
                self._again = self.container.after(150, lambda: self.layout(force=True))


def onoff_labels(choices: dict) -> tuple[str, str] | None:
    """(key of On, key of Off) when the choices are exactly On and Off (any order, in the language of the catalog), otherwise None."""
    if len(choices) != 2 or set(choices.values()) != {tr("On"), tr("Off")}:
        return None
    on = next(k for k, v in choices.items() if v == tr("On"))
    off = next(k for k, v in choices.items() if v == tr("Off"))
    return on, off


def window_objects() -> int:
    """Number of window objects (USER handles) of this process; Windows allows about 10000. 0 on other systems, which have no such limit."""
    if sys.platform != "win32":
        return 0
    import ctypes
    kernel, user = ctypes.windll.kernel32, ctypes.windll.user32
    return user.GetGuiResources(ctypes.c_void_p(kernel.GetCurrentProcess()), 1)


def set_state(widget, state: str) -> None:
    """Set the state of a dropdown or check box, but only when it changes: customtkinter draws the widget again even for the same state."""
    if widget._state != state:
        widget.configure(state=state)


class OnOffBox(ctk.CTkCheckBox):
    """Check box in place of a dropdown that offers only Off and On. It speaks the language of the dropdown (``set(label)``, ``label()``), so the
    rules of the row keep working: ``set_blocked(reason)`` greys it out while the other state is not possible (`requires`), locks and
    `enabled_when` set its state like that of any other input."""

    def __init__(self, master, on_label: str, off_label: str, text: str = "", **kw):
        self.on_label, self.off_label = on_label, off_label
        self.state_var = tk.BooleanVar(value=False)
        self.blocked = ""
        super().__init__(master, text=text, variable=self.state_var, width=24, checkbox_width=22, checkbox_height=22, **kw)

    def set(self, value, from_variable_callback=False):
        """A label of the dropdown (On / Off in the language of the catalog; anything else is Off) or the plain True / False of customtkinter."""
        if isinstance(value, str):
            value = value == self.on_label
        super().set(bool(value), from_variable_callback)

    def label(self) -> str:
        return self.on_label if self._check_state else self.off_label

    def get(self) -> str:
        """Like the dropdown: the label of the state that is shown."""
        return self.label()

    def configure(self, require_redraw=False, **kw):
        kw.pop("values", None)
        super().configure(require_redraw=require_redraw, **kw)

    def set_blocked(self, reason: str, locked: bool):
        """The other state is not possible: grey the box out (unless a row lock decides the state) and say why on hover."""
        self.blocked = reason
        if not hasattr(self, "_state_before_lock"):
            set_state(self, "disabled" if reason else "normal")
        if not hasattr(self, "_block_tip"):
            self._block_tip = Tooltip(self)
        self._block_tip.text = reason


class TabBar(ctk.CTkFrame):
    """Row of tabs with a thin vertical line between them (a CTkSegmentedButton without the lines). It offers what the program uses of the segmented
    button: ``configure(values=...)``, ``set(label)``, ``get()`` and ``_buttons_dict`` (label -> button); ``command(label)`` is called when a tab is clicked."""

    def __init__(self, master, values, command, height: int = 32):
        super().__init__(master, fg_color="transparent", height=height)
        theme = ctk.ThemeManager.theme["CTkSegmentedButton"]
        self._colors = {"selected": theme["selected_color"], "selected_hover": theme["selected_hover_color"], "unselected": theme["unselected_color"],
                        "unselected_hover": theme["unselected_hover_color"], "text": theme["text_color"], "text_disabled": theme["text_color_disabled"]}
        self._line = ("#4a4f55", "#1b1b1b")      # the lines between the tabs: dark against the grey tabs
        self._command, self._height = command, height
        self._buttons_dict: dict[str, ctk.CTkButton] = {}
        self._value = None
        self._parts: list = []
        self._lines: list = []
        self._laid_out_for = None
        self._laying_out = False
        self.bind("<Configure>", self._layout, add="+")
        self.configure(values=values)

    def configure(self, require_redraw=False, **kw):
        values = kw.pop("values", None)
        if "command" in kw:
            self._command = kw.pop("command")
        if kw:
            super().configure(require_redraw=require_redraw, **kw)
        if values is not None:
            self._build(list(values))

    def _build(self, values: list):
        for part in self._parts:
            part.destroy()
        self._parts, self._buttons_dict, self._lines = [], {}, []
        for i, label in enumerate(values):
            button = ctk.CTkButton(self, text=label, width=10, height=self._height, corner_radius=0, border_width=0, fg_color=self._colors["unselected"],
                                   hover_color=self._colors["unselected_hover"], text_color=self._colors["text"], text_color_disabled=self._colors["text_disabled"],
                                   command=lambda lab=label: self._click(lab))
            self._buttons_dict[label] = button
            self._parts.append(button)
            if i < len(values) - 1:
                line = ctk.CTkFrame(self, width=3, height=self._height, corner_radius=0, fg_color=self._line)
                self._lines.append(line)
                self._parts.append(line)
        if self._value in self._buttons_dict:
            self.set(self._value)
        self._laid_out_for = None
        self.after_idle(self._layout)

    @staticmethod
    def _text_width(button, label: str, scale: float) -> int:
        """Width the text of a tab really needs (physical pixels): what the label of the button asks for, which includes the fallback fonts of the icons and Chinese."""
        try:
            inner = button._text_label
            inner.update_idletasks()
            return inner.winfo_reqwidth()
        except (AttributeError, tk.TclError):
            return round(button.cget("font").measure(label) * 1.1 * scale)

    def _layout(self, _event=None):
        """Lay the tabs out, again if the width changed meanwhile: setting the size of a button handles waiting events, so the message of a new width can
        arrive in the middle (a nested layout would be overwritten by the rest of this one, and the last tabs were out of the window)."""
        if self._laying_out:
            return
        self._laying_out = True
        try:
            for _ in range(4):
                self._place_tabs()
                if self._laid_out_for is None or self._laid_out_for[0] == self.winfo_width():
                    break
        finally:
            self._laying_out = False

    def _place_tabs(self):
        """Tabs in lines like text: as many per line as fit into the width of the bar, each line filled to the full width (a narrow window gets a second line)."""
        buttons = list(self._buttons_dict.items())
        width = self.winfo_width()
        if not buttons or width <= 1 or self._laid_out_for == (width, len(buttons)):
            return
        self._laid_out_for = (width, len(buttons))
        scale = self._get_widget_scaling()
        line = round(3 * scale)
        minimum = [self._text_width(button, label, scale) + round(7 * scale) for label, button in buttons]
        lines: list[list[int]] = [[]]
        used = 0
        for i, need in enumerate(minimum):
            if lines[-1] and used + line + need > width:
                lines.append([])
                used = 0
            used += need + (line if lines[-1] else 0)
            lines[-1].append(i)
        if len(lines) > 1:      # the same number of lines, but of similar length (not one tab alone in the last line)
            share, done = sum(minimum) / len(lines), 0
            even: list[list[int]] = [[] for _ in lines]
            for i, need in enumerate(minimum):
                even[min(len(lines) - 1, int((done + need / 2) / share))].append(i)
                done += need
            if all(sum(minimum[i] for i in row) + line * (len(row) - 1) <= width for row in even) and all(even):
                lines = even
        height = round(self._height * scale)
        gap = round(3 * scale)
        for part in self._lines:
            part.place_forget()      # the line behind a tab at the end of a line is not used
        for row, members in enumerate(lines):
            free = width - sum(minimum[i] for i in members) - line * (len(members) - 1)
            total = sum(len(buttons[i][0]) for i in members)
            x, y = 0, row * (height + gap)
            for n, i in enumerate(members):
                w = minimum[i] + round(free * len(buttons[i][0]) / total)
                if n == len(members) - 1:
                    w = width - x          # the last tab takes what is left (no rounding gaps)
                buttons[i][1].configure(width=w / scale, height=height / scale)      # (customtkinter takes the size at configure, not at place)
                buttons[i][1].place(x=x / scale, y=y / scale)
                x += w
                if n < len(members) - 1:
                    self._lines[i].configure(width=line / scale, height=height / scale)
                    self._lines[i].place(x=x / scale, y=y / scale)
                    x += line
        super().configure(height=(len(lines) * height + (len(lines) - 1) * gap) / scale)

    def _click(self, label: str):
        self.set(label)
        if self._command:
            self._command(label)

    def set(self, label: str):
        self._value = label
        for lab, button in self._buttons_dict.items():
            chosen = lab == label
            button.configure(fg_color=self._colors["selected"] if chosen else self._colors["unselected"],
                             hover_color=self._colors["selected_hover"] if chosen else self._colors["unselected_hover"])

    def get(self):
        return self._value


HELP_DELAY = 600      # ms the mouse rests on a control before its explanation appears (the explanations of the controls; info symbols show at once)


class Tooltip:
    """Small text window shown while the mouse is over a widget (after `delay` ms)."""

    def __init__(self, widget, text: str = "", delay: int = 0):
        self.widget, self.text, self.delay, self._tip, self._job = widget, text, delay, None, None
        if not hasattr(widget, "_help_tip"):      # (the tests look the explanation of a control up here)
            widget._help_tip = self
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _enter(self, _e=None):
        if self._tip or self._job or not self.text:
            return
        if self.delay:
            self._job = self.widget.after(self.delay, self._show)
        else:
            self._show()

    def _show(self, _e=None):
        self._job = None
        text = self.text() if callable(self.text) else self.text      # a function gives a text that follows the current state
        if self._tip or not text:
            return
        self._tip = tk.Toplevel(self.widget)
        self._tip.wm_overrideredirect(True)
        self._tip.wm_geometry(f"+{self.widget.winfo_rootx() + 16}+{self.widget.winfo_rooty() + self.widget.winfo_height() + 4}")
        app = self.widget.nametowidget(".")   # the App: its font and _sc() follow the Windows scaling
        sc = getattr(app, "_sc", lambda px: px)
        tk.Label(self._tip, text=text, justify="left", wraplength=sc(520), bg="#ffffe0", fg="#202020",
                 font=getattr(app, "_font", None), relief="solid", borderwidth=1, padx=sc(8), pady=sc(5)).pack()

    def _hide(self, _e=None):
        if self._job:
            try:
                self.widget.after_cancel(self._job)
            except (ValueError, tk.TclError):
                pass
            self._job = None
        if self._tip:
            self._tip.destroy()
            self._tip = None


INFO_SYMBOL = "ⓘ"


class InfoLabel(ctk.CTkLabel):
    """Info symbol whose text is shown as a tooltip; it takes no room while there is no text."""

    def __init__(self, master, **kwargs):
        kwargs.pop("text", None)
        super().__init__(master, text=INFO_SYMBOL, text_color="gray", cursor="hand2", font=ctk.CTkFont(size=18), **kwargs)
        self.info = ""
        self.on_change = None   # called after the symbol was shown or hidden
        self._tooltip = Tooltip(self)

    def set_info(self, text: str):
        self.info = self._tooltip.text = text

    def cget(self, attribute_name):
        return self.info if attribute_name == "text" else super().cget(attribute_name)


class AutoHideInfo(InfoLabel):
    """InfoLabel for the header messages: `configure(text=...)` sets the tooltip and shows or hides the symbol."""

    def grid(self, **kwargs):
        self._grid_kwargs = kwargs
        super().grid(**kwargs)

    def configure(self, require_redraw=False, **kwargs):
        if "text" in kwargs:
            self.set_info(kwargs.pop("text"))
            if hasattr(self, "_grid_kwargs"):
                super().grid(**self._grid_kwargs) if self.info else self.grid_remove()
                if self.on_change:
                    self.on_change()
        if kwargs:
            super().configure(require_redraw=require_redraw, **kwargs)


class AutoHideLabel(ctk.CTkLabel):
    """Label that takes no room while its text is empty (keeps the header compact)."""

    def grid(self, **kwargs):
        self._grid_kwargs = kwargs
        super().grid(**kwargs)

    def configure(self, require_redraw=False, **kwargs):
        super().configure(require_redraw=require_redraw, **kwargs)
        if "text" in kwargs and hasattr(self, "_grid_kwargs"):
            if kwargs["text"]:
                super().grid(**self._grid_kwargs)
            else:
                self.grid_remove()
            if getattr(self, "on_change", None):
                self.on_change()


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        init_language()
        self.appearance = initial_appearance()
        self._apply_appearance(self.appearance)
        ctk.set_default_color_theme("blue")
        self.title(f"{APP_NAME} v{_version}")
        apply_window_icon(self)
        scale = ctk.ScalingTracker.get_window_scaling(self)
        screen_w, screen_h = self.winfo_screenwidth() / scale, self.winfo_screenheight() / scale
        self.geometry("{}x{}".format(*self._default_window_size()))
        self.minsize(int(min(900, screen_w * 0.6)), int(min(500, screen_h * 0.5)))
        saved = restore_window(load_settings().get("window"), (self.winfo_vrootx(), self.winfo_vrooty(), self.winfo_vrootwidth(), self.winfo_vrootheight()), scale)
        self._window_normal = None       # window state to save (the last normal one while the window is maximised)
        if saved:
            self._window_normal = {k: saved[k] for k in ("width", "height", "x", "y")}
            self.geometry(f"{saved['width']}x{saved['height']}" + (f"+{saved['x']}+{saved['y']}" if saved["x"] is not None else ""))
            if saved["zoomed"]:
                self.after(300, lambda: self.state("zoomed"))
        self.bind("<Configure>", self._remember_window, add="+")

        self.scene: SceneFile | None = None
        self.original: dict = {}
        self.entries: dict[str, ctk.CTkBaseClass] = {}
        self.vars: dict[str, tk.StringVar] = {}
        self.kind = "scene"
        self.param_db = load_param_db("scene")
        self.locks: list = []
        self.rules = load_transfer_rules()
        self.session: SceneSession | None = None
        self._hist: list[dict] = []
        self._hpos = -1
        self._last_key: str | None = None
        self._last_t = 0.0
        self._busy = False
        self._bulk = False      # all values are replaced at once: the display preview is drawn once at the end
        self._built_model: str | None = None
        self._built_kind: str | None = None
        self._built_db: dict = {}
        self._built_look: tuple = ()
        self._built_choices: frozenset = frozenset()
        self._last_dir: Path | None = None   # folder of the last opened/saved file (remembered in the settings file)
        saved_dir = load_settings().get("last_dir")
        if isinstance(saved_dir, str) and is_safe_dir(saved_dir):      # no network (UNC) paths from the file: checking them would contact a foreign server
            self._last_dir = Path(saved_dir)
        self._collapsed: dict[str, bool] = {}   # block -> collapsed (no longer used: the tabs show one block at a time)
        self._tab = saved_tab(load_settings().get("tab"))      # the selected tab (main menu), kept while the app runs and saved when it closes; a file without it shows the first tab
        self._tab_scroll: dict[str, float] = {}  # tab -> scroll position (pixels) it was left at; forgotten when another file / profile is shown
        self._sub_collapsed: set[str] = set()   # collapsed sub-groups (by title, kept while the app runs)
        self._cat_collapsed: set[str] = set()   # collapsed categories ("Paint")
        self._groups: dict[str, dict] = {}
        self._lazy_groups: set[str] = set()   # blocks whose rows are not built yet
        self._pending_groups: dict = {}      # menus whose rows are built later: group -> (items, container, has_preview)
        self._running_builds: dict = {}      # menus that are being built in steps: group -> generator
        self._built_before: dict = {}      # the rows that were there when the build of a menu began
        self._build_job = None
        self._doomed: list = []      # tables that are being destroyed in steps (_dispose_table)
        self._dispose_job = None
        self._reflow: list = []               # widgets whose fields wrap to the width of the window (see _reflow_all)
        self._reflow_job = None
        self._rows: dict[str, dict] = {}      # parameter id -> {"label", "widget", "sub"} (for the filter)
        self._subheads: list[dict] = []
        self._filter_job = None
        self._stash: dict[tuple, dict[str, str]] = {}   # (parameter, choice that was left) -> values the choice replaced
        self._user_slot_updaters: dict = {}      # user menu slot -> function that greys out the items that sit in another slot
        self._saved: tuple | None = None  # state key of the last loaded/saved version (for the "*" marker)

        self._scale = scale
        self._font = tkfont.Font(family="Segoe UI", size=-max(1, round(13 * scale)))  # pixel size follows the Windows scaling
        self._font_bold = tkfont.Font(family="Segoe UI", size=-max(1, round(13 * scale)), weight="bold")
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._row_parent = self.table   # parent of the widgets of the current block while the table is built
        self._c = self._theme_colors()
        self._window_mode = ctk.get_appearance_mode()        # the colours the window was built with
        AppearanceModeTracker.add(lambda _mode: self.after_idle(self._follow_system))
        # customtkinter scales its own widgets (and follows monitor changes); the plain tk widgets of the parameter
        # table are scaled here
        ctk.ScalingTracker.add_widget(self._on_scaling_changed, self)
        self._bind_shortcuts()
        for seq in ("<Control-f>", "<Control-F>"):
            self.bind(seq, lambda _e: (self.entry_search.focus_set(), "break")[1])
        for seq in ("<Control-z>", "<Control-Z>"):
            self.bind(seq, lambda _e: self.undo() or "break")
        for seq in ("<Control-y>", "<Control-Y>", "<Control-Shift-z>", "<Control-Shift-Z>"):
            self.bind(seq, lambda _e: self.redo() or "break")

    def _sync_messages(self):
        """The message area takes no room at all while there is nothing to say."""
        shown = any(label.winfo_manager() for label in (self.lbl_scene_hint, self.lbl_switch, self.lbl_warn))
        if shown and not self.messages.winfo_manager():
            self.messages.pack(fill="x", padx=8, before=self._filt)
        elif not shown and self.messages.winfo_manager():
            self.messages.pack_forget()

    def _update_clip_row(self):
        """Show the clip name row for ALL files and link it with the parameter row 00285 (title prefix)."""
        show = self.kind == "all" and "00285" in self.vars
        if show and not self.clipbar.winfo_manager():
            self.clipbar.pack(fill="x", padx=8, pady=2, before=self._head)
        elif not show and self.clipbar.winfo_manager():
            self.clipbar.pack_forget()
        if not show:
            return
        table_var = self.vars["00285"]
        self._clip_sync = True
        self.var_clip_name.set(table_var.get())
        self._clip_sync = False

        def table_changed(*_a):
            if not self._clip_sync:
                self._clip_sync = True
                self.var_clip_name.set(table_var.get())
                self._clip_sync = False

        if not getattr(table_var, "_clip_traced", False):      # one trace per variable, however often the row is updated
            table_var._clip_traced = True
            table_var.trace_add("write", table_changed)

    def _on_clip_name(self, *_a):
        if self._clip_sync or "00285" not in self.vars:
            return
        self._clip_sync = True
        self.vars["00285"].set(self.var_clip_name.get())
        self._clip_sync = False

    def _sc(self, px: int) -> int:
        """Scale a pixel value for the plain tk widgets (Windows display scaling / High DPI)."""
        return max(1, round(px * self._scale))

    def _fit_kind_switch(self):
        """Give every segment of the type switch the width of its text. The buttons can ask for a width of 1 for good when a file is loaded before their
        layout has settled (their text was cut off then)."""
        for column, (text, button) in enumerate(self.seg_kind._buttons_dict.items()):
            width = tkfont.Font(self, font=button._apply_font_scaling(button._font)).measure(text) + round(24 * button._get_widget_scaling())
            self.seg_kind.grid_columnconfigure(column, minsize=width)

    def _on_scaling_changed(self, _widget_scaling: float, window_scaling: float):
        if abs(window_scaling - self._scale) < 0.01:
            return
        self._scale = window_scaling
        self._font.configure(size=-max(1, round(13 * window_scaling)))
        self._font_bold.configure(size=-max(1, round(13 * window_scaling)))
        self._fit_kind_switch()
        if self.scene:
            self.after_idle(lambda: self._populate(reset_original=False))

    def _blend(self, color: str, target: str, amount: float) -> str:
        """`color` moved by `amount` (0..1) towards `target`, both any Tk colour; result as #rrggbb."""
        (r1, g1, b1), (r2, g2, b2) = self.winfo_rgb(color), self.winfo_rgb(target)
        mix = lambda a, b: round((a + (b - a) * amount) / 257)
        return f"#{mix(r1, r2):02x}{mix(g1, g2):02x}{mix(b1, b2):02x}"

    def _separator(self, parent, kind: str, **grid):
        """Thin horizontal line: "main" = dark and thick (between blocks and categories), "sub" = light and thin (between sub-groups)."""
        line = tk.Frame(parent, bg=self._c["sep_" + kind], height=self._sc(2 if kind == "main" else 1))
        line.grid(sticky="ew", **grid)
        return line

    def _theme_colors(self) -> dict:
        """Colours for the plain tk widgets of the parameter table (far faster than customtkinter widgets)."""
        theme = ctk.ThemeManager.theme
        mode = 1 if ctk.get_appearance_mode() == "Dark" else 0
        pick = lambda v: v[mode] if isinstance(v, (list, tuple)) else v
        bg = self.table._apply_appearance_mode(self.table.cget("fg_color"))
        # structure: sub-group cards are a little lighter (dark mode) / darker (light mode) than the table, main separators clearly darker,
        # sub-group separators a little lighter than the table
        dark = mode == 1
        return {
            "bg": bg,
            "card": self._blend(bg, "#ffffff" if dark else "#000000", 0.06),
            "card_border": self._blend(bg, "#ffffff" if dark else "#000000", 0.14),
            "sep_main": self._blend(bg, "#000000", 0.75 if dark else 0.45),
            "sep_sub": self._blend(bg, "#ffffff" if dark else "#000000", 0.16),
            "entry": pick(theme["CTkEntry"]["fg_color"]),
            "text": pick(theme["CTkEntry"]["text_color"]),
            "border": pick(theme["CTkEntry"]["border_color"]),
            "focus": pick(theme["CTkButton"]["fg_color"]),
            "label": pick(theme["CTkLabel"]["text_color"]),
            "accent": "#6cb6ff" if mode == 1 else "#1f6aa5",
            "font": self._font,
        }

    # -- menu bar ------------------------------------------------------------ #
    def _build_menu(self):
        """Menu bar (File, Edit, View, Help) with the usual shortcuts; replaces the former toolbar buttons."""
        self._menu_entries = {}
        self._menu_state = getattr(self, "_menu_state", None) or {k: "disabled" for k in ("save", "save_as", "import", "compare", "undo", "redo")}
        bar = ctk.CTkFrame(self, corner_radius=0, height=30)     # own menu bar: the native one can neither be scaled nor coloured
        bar.pack(side="top", fill="x")
        theme, mode = ctk.ThemeManager.theme, (1 if ctk.get_appearance_mode() == "Dark" else 0)
        pick = lambda v: v[mode] if isinstance(v, (list, tuple)) else v
        colors = {"entry": pick(theme["CTkEntry"]["fg_color"]), "text": pick(theme["CTkEntry"]["text_color"]), "border": pick(theme["CTkEntry"]["border_color"]),
                  "focus": pick(theme["CTkButton"]["fg_color"]), "label": pick(theme["CTkLabel"]["text_color"])}

        def new_menu(parent):
            return tk.Menu(parent, tearoff=False, font=self._font, bg=colors["entry"], fg=colors["text"], activebackground=colors["focus"],
                           activeforeground="#ffffff", selectcolor=colors["text"], borderwidth=1, relief="solid", activeborderwidth=0)

        def cascade(label, menu, help_text):
            button = ctk.CTkButton(bar, text=label, width=10, height=26, corner_radius=4, fg_color="transparent", text_color=colors["label"],
                                   hover_color=colors["border"], command=lambda: popup(button, menu))
            button.pack(side="left", padx=(4, 0), pady=2)
            Tooltip(button, help_text, delay=HELP_DELAY)

        def popup(button, menu):
            if menu is file_menu:
                self._fill_recent_menu()
            menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
            menu.grab_release()

        def add(menu, key, source, command, accel=None):
            menu.add_command(label=tr(source), command=command, accelerator=accel)
            self._menu_entries[key] = (menu, menu.index("end"))

        file_menu = new_menu(bar)
        add(file_menu, "new", "New…", self.new_file, "Ctrl+N")
        add(file_menu, "open", "Open…", self.open_file, "Ctrl+O")
        self._recent_menu = new_menu(file_menu)
        file_menu.add_cascade(label=tr("Recent files"), menu=self._recent_menu)
        add(file_menu, "save", "Save", self.save, "Ctrl+S")
        add(file_menu, "save_as", "Save As…", self.save_as, "Ctrl+Shift+S")
        file_menu.add_separator()
        add(file_menu, "import", "Import…", self.import_file, "Ctrl+I")
        add(file_menu, "compare", "Compare…", self.compare_file, "Ctrl+D")
        file_menu.add_separator()
        add(file_menu, "exit", "Exit", self.on_close, "Alt+F4")
        cascade(tr("File"), file_menu, tr("Create, open, save, import and compare files; the list of the recent files."))

        edit_menu = new_menu(bar)
        add(edit_menu, "undo", "Undo", self.undo, "Ctrl+Z")
        add(edit_menu, "redo", "Redo", self.redo, "Ctrl+Y")
        edit_menu.add_separator()
        add(edit_menu, "search", "Find", lambda: self.entry_search.focus_set(), "Ctrl+F")
        cascade(tr("Edit"), edit_menu, tr("Undo and redo changes and jump to the search field."))

        view_menu = new_menu(bar)
        lang_menu = new_menu(view_menu)
        self.var_lang = tk.StringVar(value=LANG)
        for code, name in available_languages().items():
            lang_menu.add_radiobutton(label=name, value=code, variable=self.var_lang, command=lambda c=code: self.set_language(c))
        add(view_menu, "expand_all", "Expand all", self.expand_all, "Ctrl+Shift+Down")
        add(view_menu, "collapse_all", "Collapse all", self.collapse_all, "Ctrl+Shift+Up")
        view_menu.add_separator()
        view_menu.add_cascade(label=tr("Language"), menu=lang_menu)
        look_menu = new_menu(view_menu)
        self.var_appearance = tk.StringVar(value=self.appearance)
        for mode, label in (("system", tr("System")), ("light", tr("Day")), ("dark", tr("Night"))):
            look_menu.add_radiobutton(label=label, value=mode, variable=self.var_appearance, command=lambda m=mode: self.set_appearance(m))
        view_menu.add_cascade(label=tr("Appearance"), menu=look_menu)
        view_menu.add_separator()
        add(view_menu, "reset_window", "Reset window size and position", self.reset_window)
        cascade(tr("View"), view_menu, tr("Expand or collapse the groups, choose the language and the appearance, reset the window size and position."))

        help_menu = new_menu(bar)
        help_menu.add_command(label=tr("About {app}…").format(app=APP_NAME), command=self.show_about, accelerator="F1")
        cascade(tr("Help"), help_menu, tr("Information about the program, its license and the licenses of its components."))

        self._menu_bar = bar
        self._menu_commands = {"new": self.new_file, "open": self.open_file, "save": self.save, "save_as": self.save_as, "import": self.import_file, "compare": self.compare_file,
                               "exit": self.on_close, "undo": self.undo, "redo": self.redo, "about": self.show_about,
                               "expand_all": self.expand_all, "collapse_all": self.collapse_all, "reset_window": self.reset_window}
        for key, state in self._menu_state.items():
            self._set_menu_state(key, state)
        # the former toolbar buttons: the code (and the tests) still enable / disable them by name
        for name, key in (("btn_save", "save"), ("btn_save_as", "save_as"), ("btn_undo", "undo"), ("btn_redo", "redo"), ("btn_import", "import"), ("btn_compare", "compare")):
            setattr(self, name, MenuItem(self, key))

    def _set_menu_state(self, key: str, state: str):
        self._menu_state[key] = state
        entry = self._menu_entries.get(key)
        if entry:
            entry[0].entryconfigure(entry[1], state=state)

    def _shortcut(self, key: str):
        """Keyboard shortcut of a menu entry (ignored while the entry is disabled)."""
        if self._menu_state.get(key, "normal") != "disabled":
            self._menu_commands[key]()
        return "break"

    def _bind_shortcuts(self):
        for seq, key in (("<Control-n>", "new"), ("<Control-N>", "new"), ("<Control-o>", "open"), ("<Control-O>", "open"), ("<Control-s>", "save"),
                         ("<Control-S>", "save_as"), ("<Control-Shift-s>", "save_as"), ("<Control-Shift-S>", "save_as"), ("<Control-i>", "import"),
                         ("<Control-I>", "import"), ("<Control-d>", "compare"), ("<Control-D>", "compare"), ("<Control-Shift-Down>", "expand_all"), ("<Control-Shift-Up>", "collapse_all"), ("<Control-q>", "exit"), ("<Control-Q>", "exit"), ("<F1>", "about")):
            self.bind(seq, lambda _e, k=key: self._shortcut(k))

    def show_about(self, invisible: bool = False):
        dialog = AboutDialog(self, invisible=invisible)
        if not invisible:
            dialog.after(50, dialog.grab_set)
            self.wait_window(dialog)
        return dialog

    def set_language(self, code: str):
        """Switch the language at run time: the whole window (menus, labels, notes, dropdowns) is rebuilt in the new language."""
        global LANG
        if code == LANG or code not in available_languages():
            return
        LANG = code
        save_language(code)
        self._rebuild_window()

    def set_appearance(self, mode: str):
        """Switch between system setting, day and night mode: the plain tk widgets and menus do not follow by themselves, so the window is rebuilt."""
        if mode not in APPEARANCES or mode == self.appearance:
            return
        self.appearance = mode
        save_settings(appearance=mode)
        self._apply_appearance(mode)
        self._rebuild_window()

    @staticmethod
    def _apply_appearance(mode: str):
        """Set the customtkinter mode. "system" only marks the mode as system-controlled, the tracker looks at the system a moment later
        (polling): detect it now, otherwise the window would be built with the colours of the previous mode."""
        ctk.set_appearance_mode(mode)
        if mode == "system":
            AppearanceModeTracker.init_appearance_mode()

    def _follow_system(self, *_args):
        """The system switched between light and dark while the mode is "system": build the window again with the new colours."""
        if self.appearance == "system" and self._window_mode != ctk.get_appearance_mode():
            self._rebuild_window()

    def _rebuild_window(self):
        """Build all widgets again (new language or colours) and show the current file in them."""
        keep = (self.var_search.get(), self.var_changed.get(), self.var_known.get())
        for widget in self.winfo_children():
            widget.destroy()
        self._doomed = []      # (a table that was waiting for its destruction is gone with the window content)
        self._build()
        self._c = self._theme_colors()
        self._window_mode = ctk.get_appearance_mode()
        self._row_parent = self.table
        self.var_search.set(keep[0])
        self.var_changed.set(keep[1])
        self.var_known.set(keep[2])
        if self.scene:
            self._apply_kind(self.kind)         # databases in the new language
            self._populate(reset_original=False)
            self._update_title()
            self._update_history_buttons()
        else:
            self.param_db = load_param_db(self.kind)
            self.locks = load_param_locks(self.kind)
            self.title(f"{APP_NAME} v{_version}")
        self.lbl_switch.configure(text="")

    def _bars_changed(self):
        """The right-hand texts of the header and the search bar changed (file name, checksum, count): lay the bars out again when the sizes are known."""
        def relayout():
            for bar in (getattr(self, "_head_flow", None), getattr(self, "_filt_flow", None)):
                try:
                    if bar is not None and bar.container.winfo_exists():
                        bar.layout(force=True)
                except tk.TclError:
                    pass
        self.after_idle(relayout)

    def _tr_width(self, source: str, minimum: int) -> int:
        """Width (unscaled pixels) of a button or dropdown for the longest translation of a text."""
        return max(minimum, max(round(self._font.measure(t) / self._scale) for t in tr_all(source)) + 40)

    def _build(self):
        self._build_menu()

        self.clipbar = ctk.CTkFrame(self)      # ALL files only: clip name and start number (packed by _update_clip_row)
        lbl_clip = ctk.CTkLabel(self.clipbar, text=tr("Clip name"))
        lbl_clip.pack(side="left", padx=(10, 4), pady=3)
        self.var_clip_name = tk.StringVar()
        self.entry_clip = ctk.CTkEntry(self.clipbar, textvariable=self.var_clip_name, width=260, height=26)
        self.entry_clip.pack(side="left", padx=4)
        clip_text = tr("Clip name: the text every new clip name starts with (the title prefix). The running clip number (Number Set) is not stored in the ALL file: the camera counts it itself.")
        Tooltip(lbl_clip, clip_text, delay=HELP_DELAY)
        Tooltip(self.entry_clip, clip_text, delay=HELP_DELAY)
        self._clip_sync = False

        head = ctk.CTkFrame(self)
        head.pack(fill="x", padx=8, pady=2)
        self._head = head
        self.lbl_kind = ctk.CTkLabel(head, text=tr("Type"))
        self.var_kind = tk.StringVar(value="SCENE")
        self.seg_kind = ctk.CTkSegmentedButton(
            head, values=["SCENE", "ALL", "USER"], variable=self.var_kind, command=self._switch_kind, state="disabled", height=26
        )
        self._fit_kind_switch()
        lbl_id = ctk.CTkLabel(head, text=tr("File ID"))
        self.var_name = tk.StringVar()
        entry_name = ctk.CTkEntry(head, textvariable=self.var_name, width=170, height=26)
        self.var_name.trace_add("write", lambda *_a: self._record("__name__"))
        lbl_no = ctk.CTkLabel(head, text=tr("File no."))
        self.var_number = tk.StringVar()
        self.entry_number = ctk.CTkEntry(head, textvariable=self.var_number, width=54, height=26, justify="center")
        self.entry_number.bind("<FocusOut>", lambda _e: self._pad_number())
        self.var_number.trace_add("write", self._on_number)
        self.var_clip_name.trace_add("write", self._on_clip_name)
        self.lbl_model = ctk.CTkLabel(head, text=tr("Model"))
        self.var_model = tk.StringVar()
        self.menu_model = ctk.CTkOptionMenu(
            head, values=list(MODELS), variable=self.var_model, width=118, height=26, command=self._switch_model, state="disabled"
        )
        info = ctk.CTkFrame(head, fg_color="transparent")   # checksum and file, right-aligned in the control row (a line of its own in a narrow window)
        self.lbl_status = ctk.CTkLabel(info, text=tr("No file loaded"), anchor="e")
        self.lbl_status.pack(side="right", padx=(6, 0))
        self.lbl_sum = ctk.CTkLabel(info, text="")
        self.lbl_sum.pack(side="right", padx=(6, 10))
        Tooltip(self.lbl_sum, tr("The first line of the file holds a checksum (MD5) of the rest. It is checked when a file is opened and calculated again when you save."), delay=HELP_DELAY)
        self._head_flow = FlowRow(head, [self.lbl_kind, self.seg_kind, lbl_id, entry_name, lbl_no, self.entry_number, self.lbl_model, self.menu_model], right=(info,))
        # explanations of the header controls; the ones with a lock mark (type, model) get the reason in front of the text, see _update_lock_marks
        buttons = self.seg_kind._buttons_dict
        self._header_help = {
            self.lbl_kind: tr("File type. The camera knows three kinds of settings files: SCENE, ALL and USER. This switch decides which kind you edit; values that the other kind has no place for are kept and come back when you switch back."),
            buttons["SCENE"]: tr("SCENE file: the picture look of one scene (paint settings such as gamma, matrix, detail, knee, white balance). Scene files only exist in Custom mode, not in Cine EI."),
            buttons["ALL"]: tr("ALL file: nearly all camera settings in one file. It holds everything a scene file holds plus recording format, audio, viewfinder, timecode, system and more. In Cine EI mode only ALL files can be saved."),
            buttons["USER"]: tr("USER file: the user menu of the camera, up to 20 menu items you put together for quick access, with the sub-elements chosen for each item."),
            self.lbl_model: tr("Camera model the file is made for. Switching converts the values to the other model; what the other model cannot hold (in a user menu: menu items and sub-elements) is kept and returns when you switch back."),
            self.menu_model: tr("Camera model the file is made for. Switching converts the values to the other model; what the other model cannot hold (in a user menu: menu items and sub-elements) is kept and returns when you switch back."),
        }
        for widget, text in self._header_help.items():
            widget._lock_tip = Tooltip(widget, text, delay=HELP_DELAY)
        Tooltip(lbl_id, tr("Name stored inside the file (at most 16 characters); the camera shows it in its file list. It is not the file name on the card, that comes from type and number (see File no.)."), delay=HELP_DELAY)
        Tooltip(entry_name, tr("Name stored inside the file (at most 16 characters); the camera shows it in its file list. It is not the file name on the card, that comes from type and number (see File no.)."), delay=HELP_DELAY)
        no_text = lambda: tr("Number from 000 to 999. Type and number make the file name on the card, and the camera finds the file by this name. Right now: {name}").format(
            name=f"{self.var_number.get().zfill(3) if self.var_number.get() else 'NNN'}{self._ext()}")      # (the extension carries its dot)
        Tooltip(lbl_no, no_text, delay=HELP_DELAY)
        self._no_tip = Tooltip(self.entry_number, no_text, delay=HELP_DELAY)


        self.messages = messages = ctk.CTkFrame(self, fg_color="transparent", height=0)
        self.lbl_scene_hint = AutoHideInfo(messages)
        self.lbl_scene_hint.grid(row=0, column=0, padx=8, sticky="w")
        self.lbl_scene_hint.grid_remove()
        self.lbl_switch = AutoHideInfo(messages)
        self.lbl_switch.grid(row=1, column=0, padx=8, sticky="w")
        self.lbl_switch.grid_remove()
        self.lbl_warn = AutoHideLabel(messages, text="", text_color=WARNING_COLOR, anchor="w", justify="left", wraplength=840)
        self.lbl_warn.grid(row=2, column=0, padx=8, sticky="w")
        self.lbl_warn.grid_remove()   # only shown while there are plausibility warnings

        for label in (self.lbl_scene_hint, self.lbl_switch, self.lbl_warn):
            label.on_change = self._sync_messages
        filt = ctk.CTkFrame(self)
        self._filt = filt
        filt.pack(fill="x", padx=8, pady=(2, 2))
        lbl_search = ctk.CTkLabel(filt, text=tr("Search"))
        self.var_search = tk.StringVar()
        self.entry_search = ctk.CTkEntry(filt, textvariable=self.var_search, width=240, height=26)
        self.entry_search.bind("<Escape>", lambda _e: self._clear_filter())
        self.var_search.trace_add("write", lambda *_a: self._schedule_filter())
        self.var_changed = tk.BooleanVar(value=False)
        self.var_known = tk.BooleanVar(value=False)
        box_changed = ctk.CTkCheckBox(filt, text=tr("changed only"), variable=self.var_changed, command=self._schedule_filter, width=20, checkbox_width=20, checkbox_height=20)
        box_known = ctk.CTkCheckBox(filt, text=tr("known only"), variable=self.var_known, command=self._schedule_filter, width=20, checkbox_width=20, checkbox_height=20)
        button_clear = ctk.CTkButton(filt, text="✕", width=30, height=26, command=self._clear_filter)
        button_expand = ctk.CTkButton(filt, text=tr("Expand all"), width=self._tr_width("Expand all", 100), height=26, command=self.expand_all)
        button_collapse = ctk.CTkButton(filt, text=tr("Collapse all"), width=self._tr_width("Collapse all", 100), height=26, command=self.collapse_all)
        self.lbl_filter = ctk.CTkLabel(filt, text="", text_color="gray")
        self._filt_flow = FlowRow(filt, [lbl_search, self.entry_search, box_changed, box_known, button_clear, button_expand, button_collapse], right=(self.lbl_filter,))
        search_text = tr("Type part of a parameter name, an ID number or a value to show only the matching rows, in all tabs. With several words, every word must match. Esc clears the field. Shortcut: Ctrl+F.")
        Tooltip(lbl_search, search_text, delay=HELP_DELAY)
        Tooltip(self.entry_search, search_text, delay=HELP_DELAY)
        Tooltip(box_changed, tr("Show only the rows whose value you changed since the file was loaded."), delay=HELP_DELAY)
        Tooltip(box_known, tr("Hide the parameters whose meaning is not known yet (they only show raw numbers)."), delay=HELP_DELAY)
        Tooltip(button_clear, tr("Clear the search field and both checkboxes: all rows are shown again."), delay=HELP_DELAY)
        Tooltip(button_expand, tr("Open all blocks of the current tab."), delay=HELP_DELAY)
        Tooltip(button_collapse, tr("Close all blocks of the current tab."), delay=HELP_DELAY)
        # tabs for the main blocks (Video, Audio, ...): only the selected block is in the table, so the table stays short
        tabs = ctk.CTkFrame(self, fg_color="transparent")
        tabs.pack(fill="x", padx=8, pady=(0, 2))
        self.seg_tabs = TabBar(tabs, values=list(self._tab_labels().values()), command=self._on_tab, height=32)
        self.seg_tabs.pack(fill="x", expand=True)
        self.jump_buttons = {}
        self._refresh_tabs()

        self._tables: dict[tuple, dict] = {}     # built tables of the profiles (type, model) that are not shown at the moment
        self._active_key: tuple | None = None
        self.table = self._new_table()
        self.table.pack(fill="both", expand=True, padx=8, pady=(2, 8))

    def _new_table(self):
        table = ctk.CTkScrollableFrame(self)
        quiet_scrollbar(table._scrollbar)
        table._parent_canvas.bind("<Configure>", lambda e: self._schedule_reflow(), add="+")
        table.grid_columnconfigure(0, weight=1)
        return table

    # -- actions ----------------------------------------------------------- #
    def _remember_recent(self, path: Path):
        """Put the file at the top of the list of recent files (File menu); kept in the settings file."""
        self._recent = with_recent(getattr(self, "_recent", None) or clean_recent(load_settings().get("recent_files")), path)
        save_settings(recent_files=self._recent)

    def _recent_existing(self) -> list[str]:
        """Recent files that still exist (checked when the menu opens; network paths are not checked)."""
        if not hasattr(self, "_recent"):
            self._recent = clean_recent(load_settings().get("recent_files"))
        found = []
        for item in self._recent:
            try:
                if Path(item).is_file():
                    found.append(item)
            except (OSError, ValueError):
                pass
        return found

    def _fill_recent_menu(self):
        """Rebuild the submenu File > Recent files (newest first, numbered 1 to 10)."""
        menu = self._recent_menu
        menu.delete(0, "end")
        items = self._recent_existing()
        if not items:
            menu.add_command(label=tr("(none)"), state="disabled")
            return
        for number, item in enumerate(items, 1):
            menu.add_command(label=f"{number}  {Path(item).name}   –   {Path(item).parent}", command=lambda i=item: self.open_recent(i))

    def open_recent(self, item: str):
        if self._confirm_discard(tr("Open")):
            self.open_path(Path(item))

    def _ask_open_file(self, title: str, filetypes: list) -> str:
        """Own open dialog with the preview of the marked file; returns the chosen path or an empty string."""
        dialog = FileOpenDialog(self, title, self._last_dir, filetypes)
        dialog.after(50, dialog.grab_set)
        self.wait_window(dialog)
        return dialog.result

    def open_file(self):
        path = self._ask_open_file(tr("Open file"), [
            ("Sony SCENE/ALL/USER File", "*.SCENE *.ALL *.USER"),
            ("Sony SCENE File", "*.SCENE"),
            ("Sony ALL File", "*.ALL"),
            ("Sony USER Menu File", "*.USER"),
            (tr("All files"), "*.*"),
        ])
        if path and self._confirm_discard(tr("Open")):
            self.open_path(Path(path))

    def _ask_model(self) -> str | None:
        """The camera (FS7 / FS7M2) a new file is for, None when the dialog is cancelled."""
        dialog = ModelDialog(self)
        dialog.after(50, dialog.grab_set)
        self.wait_window(dialog)
        return dialog.result

    def new_file(self):
        """Ask for the camera (FS7 / FS7M2) and start a new file: in the ALL type, with all values of the factory state (the FS7: of the template);
        the SCENE side is there, too, and can be switched to."""
        if not self._confirm_discard(tr("New")):
            return
        model = self._ask_model()
        if model and self.kind == "user":      # a new user menu is an empty one
            self.new_user_for_model(model)
            return
        if model and self.new_for_model(model) and self.session and self.session.can_switch_kind():
            self._switch_kind("ALL")
            self._history_reset()        # the new file itself is the starting point, not an edit: nothing to undo, no asterisk
            self.lbl_switch.configure(text="")

    def new_user_for_model(self, model: str) -> bool:
        """Start a new user menu file for the model: no menu item in the 20 slots, every sub-element flag off."""
        params = empty_user_params(model)
        if params is None:
            messagebox.showwarning(APP_NAME, tr("There is no template for {model}.").format(model=model))
            return False
        self.scene = SceneFile(name="NEW", model=model, params=params)
        self._adopt("user")
        self.lbl_status.configure(text=tr("New (empty user menu)"))
        self._bars_changed()
        self._history_reset()
        return True

    def new_for_model(self, model: str) -> bool:
        params = new_scene_params(model)
        if params is None:
            messagebox.showwarning(APP_NAME, tr("There is no template for {model}.").format(model=model))
            return False
        self.scene = SceneFile(name="NEW", model=model, params=params)
        self._adopt("scene")
        factory_all = factory_params(model, "all")
        if factory_all is not None and self.session is not None:
            key = f"all:{model}"            # the ALL side of the new file is the factory ALL file, like a profile that was visited already
            self.session.store[key] = dict(factory_all)
            self.session.baseline[key] = dict(factory_all)
        factory = factory_all is not None and factory_params(model, "scene") is not None
        self.lbl_status.configure(text=tr("New (factory state of the camera)") if factory else tr("New (factory values, own recording format and area)"))
        self._bars_changed()
        return True

    def open_path(self, path: Path) -> bool:
        """Load a file by extension (also used for the command line). Shows an error dialog on failure."""
        ext = path.suffix.lower()
        loader = LOADERS.get(ext)
        if loader is None:
            if ext in FILE_TYPES:
                msg = tr("{type} ({name}) is not supported yet (no sample files).").format(type=FILE_TYPES[ext], name=path.name)
            else:
                msg = tr("Unknown file type {ext}. Supported: {types}").format(ext=repr(path.suffix), types=", ".join(sorted(FILE_TYPES)))
            messagebox.showwarning(APP_NAME, msg)
            return False
        try:
            self.scene = loader(path)
        except (SceneFileError, OSError) as exc:
            messagebox.showerror(APP_NAME, tr("The file could not be read:\n{error}").format(error=exc))
            return False
        self._last_dir = path.parent
        save_settings(last_dir=str(path.parent))
        self._remember_recent(path)
        self.scene.number = path.stem if len(path.stem) == 3 and path.stem.isdigit() else ""
        return self._adopt(KIND_OF_EXT[ext])

    def _adopt(self, kind: str) -> bool:
        """Make self.scene the current file of the given type (session, parameter database, table)."""
        self.kind = kind
        self._stash = {}
        self.param_db = load_param_db(kind)
        self.locks = load_param_locks(kind)
        models = param_db_models(kind)
        db_applies = models is None or self.scene.model in models
        if not db_applies:
            self.param_db = {}  # IDs of another model would be labelled wrongly
            self.locks = []
        can_models = self.scene.model in MODELS and db_applies
        can_kind = self.scene.model in load_id_map() and db_applies
        self.session = SceneSession(self.scene, self.param_db, self.rules, kind) if (can_models or can_kind) else None
        if self.session and kind == "scene" and can_kind:
            self.lbl_switch.configure(text="")
        elif self.session and kind == "scene":
            self.lbl_switch.configure(text=tr("Switching between SCENE and ALL exists only for {models} so far (no mapping for {model}).").format(
                models=", ".join(load_id_map()), model=self.scene.model))
        elif self.session and kind == "user":
            self.lbl_switch.configure(text=tr("User menu file: the 20 slots of the camera's user menu, with the sub-elements of each menu item."))
        elif self.session:
            self.lbl_switch.configure(text="")   # nothing to report: the disabled model menu already shows that
        elif kind == "all" and not db_applies:
            self.lbl_switch.configure(text=tr("ALL file for {model}: the parameter mapping applies to {models} only so far; only raw values are shown.").format(
                model=self.scene.model, models=", ".join(models)))
        else:
            self.lbl_switch.configure(text=tr("The model {model} does not support a model switch.").format(model=repr(self.scene.model)))
        if not self.scene.checksum_ok:      # a file edited by hand: say so, saving with the program repairs it
            note = tr("Checksum wrong: the file was probably edited by hand. It is repaired when you save.")
            current = self.lbl_switch.cget("text")
            self.lbl_switch.configure(text=f"{note}\n{current}" if current else note)
        self._saved = None
        if self._can_refresh_in_place():
            self._refresh_in_place(reset_original=True)
        else:
            self._populate()
        self._history_reset()
        if PARAM_DB_ERRORS.get(kind):
            messagebox.showerror(APP_NAME, tr("The parameter database could not be read, only raw values are shown:\n{error}\n\nCheck the file and open it again.").format(
                error=PARAM_DB_ERRORS[kind]))
        return True

    TABLE_STATE = ("table", "entries", "vars", "_groups", "_rows", "_subheads", "_cats", "_lazy_groups", "_pending_groups", "_reflow",
                   "_built_model", "_built_kind", "_built_db", "_built_look", "_built_choices")

    def _look(self) -> tuple:
        """What the built widgets depend on besides the values: a table built for another look must be rebuilt."""
        return (SHOW_RAW_VALUES, LANG, self._scale, ctk.get_appearance_mode())

    def _table_key(self) -> tuple:
        return (self.kind, self.scene.model)

    def _user_choice_keys(self) -> frozenset:
        """The menu items the slots of a user menu file offer (known names and the unnamed numbers of this file): a table built with other ones is stale."""
        if self.kind != "user" or self.scene is None:
            return frozenset()
        return frozenset(user_menu_choices((self.scene.params.get(f"{slot:05d}", "") for slot in range(1, USER_SLOTS + 1)), self.scene.model))

    def _table_valid(self, state: dict) -> bool:
        return (state["_built_db"] == self.param_db and state["_built_look"] == self._look() and set(state["vars"]) == set(self.scene.params)
                and state["_built_choices"] == self._user_choice_keys())

    def _swap_table(self, key: tuple, state: dict):
        """Show the table that was built earlier for the profile `key`; the table shown so far is kept for the way back."""
        if self._active_key is not None:
            self._tables[self._active_key] = {a: getattr(self, a) for a in self.TABLE_STATE}
            if getattr(self, "_table_sizes", None) is not None:
                self._table_sizes[self._active_key] = self._widget_count(self.table)
        self.table.pack_forget()
        for attr, value in state.items():
            setattr(self, attr, value)
        self._row_parent = self.table
        self._active_key = key
        self._tab_scroll = {}

    def _drop_tables(self):
        for state in self._tables.values():
            state["table"].destroy()
        self._tables = {}
        self._table_sizes = {}

    def _spare_window_objects(self, leaving: bool = False):
        """Before more is shown: destroy the tables that are not shown (`leaving`: self.table, too, if it is cached) if the process owns many
        window objects already."""
        if (self._doomed or self._tables) and window_objects() > WINDOW_OBJECT_LIMIT:
            while self._doomed:
                self._doomed.pop().destroy()
            for key in [k for k, state in self._tables.items() if leaving or state["table"] is not self.table]:
                self._tables.pop(key)["table"].destroy()
                getattr(self, "_table_sizes", {}).pop(key, None)

    def _dispose_table(self, table):
        """Take a table off the screen and destroy it in small steps while the program is idle (all at once takes about 6 s for an ALL file)."""
        table.pack_forget()
        if not DEFER_TABS:
            table.destroy()
            return
        for old in self._doomed:      # at most one table waits: window objects are limited
            old.destroy()
        self._doomed = [table]
        if self._dispose_job is None:
            self._dispose_job = self.after(300, self._dispose_step)

    def _dispose_step(self):
        self._dispose_job = None
        end = time.monotonic() + DISPOSE_SECONDS
        while self._doomed and time.monotonic() < end:
            table = self._doomed[-1]
            container = next(iter(table.winfo_children()), None)
            card = next(iter(container.winfo_children()), None) if container is not None else None
            if card is not None:
                card.destroy()
            elif container is not None:
                container.destroy()
            else:
                self._doomed.pop().destroy()
        if self._doomed:
            self._dispose_job = self.after(10, self._dispose_step)

    @staticmethod
    def _widget_count(widget) -> int:
        count, stack = 0, [widget]
        while stack:
            w = stack.pop()
            count += 1
            stack.extend(w.winfo_children())
        return count

    def _keep_left_table(self):
        """The table that is left stays cached for the way back, but only as long as all cached tables plus the one that is going to be built stay below
        TABLE_WIDGET_BUDGET widgets: every Tk widget is a Windows object and a process may own about 10000 of them ("No more menus can be allocated").
        The oldest tables are dropped first."""
        sizes = getattr(self, "_table_sizes", None)
        if sizes is None:
            sizes = self._table_sizes = {}
        self._tables[self._active_key] = {a: getattr(self, a) for a in self.TABLE_STATE}
        sizes[self._active_key] = self._widget_count(self.table)
        estimate = TABLE_ESTIMATE.get(self.kind, 2500)       # size of the table that is going to be built
        for key in list(self._tables):
            if sum(sizes.get(k, 0) for k in self._tables) + estimate <= TABLE_WIDGET_BUDGET:
                break
            self._dispose_table(self._tables.pop(key)["table"])      # may be the table that is left (then the caller must not touch it any more)
            sizes.pop(key, None)

    def _populate(self, reset_original: bool = True):
        """Show the parameter table of the current profile (type, model): a table built before is reused (only its values are
        updated), otherwise it is built. Building takes seconds for an ALL file (about 1000 widgets), so every profile keeps its
        table while it is not shown; the table is taken off the screen while it is built: every new widget otherwise triggers
        a layout of the whole window."""
        key = self._table_key()
        state = self._tables.pop(key, None)
        if state is not None and (key == self._active_key or not self._table_valid(state)):
            state["table"].destroy()
            state = None
        if state is not None:
            self._finish_build()      # (the table that is left is kept complete)
            self._swap_table(key, state)         # not shown yet: its values are updated before it is laid out
            self._table_header()
            self._refresh_in_place(reset_original)
            self._table_footer()
            self.table.pack(fill="both", expand=True, padx=8, pady=(2, 8))
            self.update_idletasks()
            self._reflow_all()
            return
        if key != self._active_key and self._active_key is not None and self.vars:
            if self._pending_groups and TABLE_ESTIMATE.get(self._active_key[0], 2500) + TABLE_ESTIMATE.get(self.kind, 2500) > TABLE_WIDGET_BUDGET:
                self._cancel_build()      # both tables do not fit (two ALL tables): the one we leave goes, so its missing rows need not be built first
                self._dispose_table(self.table)
            else:
                self._finish_build()
                self._keep_left_table()      # keep the table we leave (within the budget of widgets)
            with contextlib.suppress(tk.TclError):      # (destroyed by the budget when it did not fit)
                self.table.pack_forget()
            self._spare_window_objects(leaving=True)
            self.table = self._new_table()
            self.entries, self.vars = {}, {}
        else:
            self._drop_tables()      # rebuilt for a new look (language, scale, raw values) or database: the others are stale
        scroll = self.table._parent_canvas.yview()[0]
        self._scroll_hint = scroll
        canvas = self.table._parent_canvas
        scroll_command = canvas.cget("yscrollcommand")
        canvas.configure(yscrollcommand="")   # the scrollbar redraw after every new row is the slowest part
        self.table.pack_forget()
        try:
            with lazy_layout():
                self._populate_rows(reset_original)
        finally:
            self.table.pack(fill="both", expand=True, padx=8, pady=(2, 8))
            canvas.configure(yscrollcommand=scroll_command)
        self._active_key = key
        self.update_idletasks()
        self._reflow_all()
        self.table._parent_canvas.yview_moveto(scroll)

    def _reflow_all(self):
        """Lay out the wrapped fields of step widgets for the current width of the table."""
        self._reflow_job = None
        canvas = self.table._parent_canvas
        right = canvas.winfo_rootx() + canvas.winfo_width() - self._sc(24)
        for widget in self._reflow:
            try:
                if not widget.winfo_ismapped():
                    continue      # rows of folded blocks: laid out when they appear (<Map>, see _add_reflow)
                available = right - widget.winfo_rootx()      # the room between the row and the right edge
                if available > 0:
                    widget._relayout(available)
            except tk.TclError:
                pass

    def _add_reflow(self, widget):
        """Register a widget that wraps to the width of the window. It is laid out again when it appears: until then it has no position
        and was laid out with a guess (the first line of a tab that is built hidden)."""
        self._reflow.append(widget)
        tk.Misc.bind(widget, "<Map>", self._schedule_reflow, add="+")

    def _schedule_reflow(self, _event=None):
        """Wrap the rows to the new width. While the window edge is dragged Windows runs its own loop and the timers of Tk wait until the mouse
        button is released: so the layout is done right away (at most every 50 ms) and a delayed one follows for the last size."""
        now = time.monotonic()
        if now - getattr(self, "_reflow_last", 0.0) >= 0.05:
            self._reflow_last = now
            self._reflow_all()
            self.update_idletasks()
            self._reflow_last = time.monotonic()      # (the time the layout took does not count)
        if self._reflow_job is not None:
            self.after_cancel(self._reflow_job)
        self._reflow_job = self.after(120, self._reflow_all)

    def _populate_rows(self, reset_original: bool = True):
        s = self.scene
        self._busy = True
        scroll = self._scroll_hint
        self._tab_scroll = {}
        for w in self.table.winfo_children():
            w.destroy()
        self.entries.clear()
        self.vars.clear()
        if reset_original:
            self.original = dict(s.params)
        self.var_name.set(s.name)
        self.var_number.set(s.number)
        self._table_header()
        self._built_model = s.model
        self._built_kind = self.kind
        self._built_db = self.param_db
        self._built_look = self._look()
        self._built_choices = self._user_choice_keys()
        self._groups = {}
        self._rows = {}
        self._subheads = []
        self._cats = []
        self._lazy_groups = set()
        self._reflow = []
        by_group = {g: [] for g, _title in GROUPS}
        for key, value in s.params.items():
            info = self.param_db.get(key)
            by_group[menu_of(info)].append((key, value, info))

        def sort_key(item):
            key, _value, info = item
            sub = info.get("subgroup", "Other") if info else ""
            order = info.get("order", 99) if info else 99
            return (SUBGROUP_ORDER.index(sub) if sub in SUBGROUP_ORDER else len(SUBGROUP_ORDER), sub, order, key)

        present = [g for g, _title in GROUPS if by_group[g] or (g == "vf" and self.kind == "all")]
        order = [g for g, _title in self._group_order() if g in present]
        active = self._tab if self._tab in present else (order[0] if order else None)      # (the tab that is shown)
        self._pending_groups, self._running_builds, self._built_before = {}, {}, {}
        table_row = 0
        for group, title in GROUPS:
            items = sorted(by_group[group], key=sort_key)
            has_preview = group == "vf" and self.kind == "all"      # the VF tab always shows the virtual monitor of an ALL file
            if not items and not has_preview:
                continue
            sep = self._separator(self.table, "main", row=table_row, column=0, pady=(self._sc(10), 0)) if table_row else None
            header = ctk.CTkButton(
                self.table, text="", anchor="w", height=32, corner_radius=6,
                fg_color=("gray75", "gray25"), hover_color=("gray70", "gray30"), text_color=("gray10", "gray90"),
                command=lambda g=group: self._toggle_group(g),
            )
            header.grid(row=table_row + 1, column=0, sticky="ew", padx=self._sc(2), pady=(self._sc(6), self._sc(2)))
            container = tk.Frame(self.table, bg=self._c["bg"])
            container.grid(row=table_row + 2, column=0, sticky="ew")
            container.grid_columnconfigure(0, minsize=self._sc(310))
            container.grid_columnconfigure(1, weight=1)
            self._groups[group] = {"title": tr(title), "header": header, "container": container, "count": len(items),
                                   "keys": [k for k, _v, _i in items], "visible": len(items), "sep": sep}
            self._row_parent = container
            if group != active and DEFER_TABS:      # the rows of the menus that are not shown are built when their tab is opened (or in the background)
                self._defer_group(group, items, container, has_preview)
            else:
                for _step in self._build_group_rows(group, items, container, has_preview):
                    pass
            table_row += 3
        self._row_parent = self.table
        for wkey, widget in self.entries.items():
            deps = getattr(widget, "_derived_deps", None)
            if deps:
                for pid in deps:
                    if pid in self.vars:
                        self.vars[pid].trace_add("write", lambda *_a, w=widget, k=wkey: (w._refresh(), self._paint_mark(k)))
                widget._refresh()
        self._refresh_vf_preview()      # the VF block is built before the System block that holds the switches (ALL 00175)
        self._table_footer()
        self.update_idletasks()
        self.table._parent_canvas.yview_moveto(scroll)
        self._schedule_build()

    def _defer_group(self, group: str, items: list, container, has_preview: bool):
        """Leave the rows of a menu unbuilt: the variables exist (the file values are complete), the rows are built by _build_pending when the tab is
        opened, when a filter needs them, or in the background (a table of an ALL file has about 1000 widgets and building them all took seconds)."""
        for key, value, info in items:
            var = tk.StringVar(value=value)
            var.trace_add("write", lambda *_a, k=key: self._on_edit(k))
            self.vars[key] = var
            self._rows[key] = {"label": None, "widget": None, "sub": None, "info": info, "lazy": True}
        self._pending_groups[group] = (items, container, has_preview)
        self._apply_group_state(group)

    def _build_group_rows(self, group: str, items: list, container, has_preview: bool):
        """The rows of one menu (sub-group cards, labels and widgets); `self.vars` may hold the variables already (deferred menu)."""
        previous_parent = self._row_parent
        self._row_parent = container
        row, current_sub, sub_info = 0, None, None
        if has_preview:
            self._build_vf_preview(container).grid(row=0, column=0, columnspan=2, sticky="ew", padx=self._sc(5), pady=(self._sc(4), self._sc(6)))
            row = 1
        if group == "unknown" and self._tab != "unknown":
            # the rows without a database entry (about 180 in an ALL file) are built when the tab is opened; rows that have an entry
            # (sub-group "Other") are built at once because they need their description and widget
            lazy = [(key, value) for key, value, info in items if info is None]
            items = [(key, value, info) for key, value, info in items if info is not None]
            for key, value in lazy:
                var = self.vars.get(key)
                if var is None:
                    var = tk.StringVar(value=value)
                    var.trace_add("write", lambda *_a, k=key: self._on_edit(k))
                self.vars[key] = var
                self._rows[key] = {"label": None, "widget": None, "sub": None, "info": None, "lazy": True}
            if lazy:
                self._lazy_groups.add(group)
        card, card_row, first_sub, built = container, 0, True, 0
        for key, value, info in items:
            sub = (info.get("subgroup", "Other") if info else None)
            if sub is not None and sub != current_sub:
                category = sub.split(" › ")[0] if " › " in sub and sub.split(" › ")[0] in CATEGORIES else None
                if category and not any(c["title"] == category for c in self._cats):
                    cat_sep = self._separator(container, "main", row=row, column=0, columnspan=2, pady=(self._sc(12), 0))
                    cat_label = tk.Label(container, text="", anchor="w", bg=self._c["bg"], fg=self._c["label"], font=self._font_bold, cursor="hand2")
                    cat_label.grid(row=row + 1, column=0, columnspan=2, sticky="w", padx=self._sc(5), pady=(self._sc(6), self._sc(2)))
                    cat_info = {"label": cat_label, "sep": cat_sep, "title": category, "subs": [], "group": group}
                    cat_label.bind("<Button-1>", lambda _e, ci=cat_info: self._toggle_cat(ci))
                    self._set_cat_text(cat_info)
                    self._cats.append(cat_info)
                    row += 2
                    first_sub = True
                # every sub-group is a rounded card (slightly different fill); a thin light line separates it from the previous one
                wrap = tk.Frame(container, bg=self._c["bg"])
                wrap.grid(row=row, column=0, columnspan=2, sticky="ew", padx=(self._sc(24 if category else 5), self._sc(5)))
                wrap.grid_columnconfigure(0, weight=1)
                if not first_sub:
                    self._separator(wrap, "sub", row=0, column=0, pady=(self._sc(5), self._sc(5)))
                first_sub = False
                card = ctk.CTkFrame(wrap, corner_radius=10, fg_color=self._c["card"], border_width=1, border_color=self._c["card_border"])
                card.grid(row=1, column=0, sticky="ew", ipady=self._sc(3))
                card.grid_columnconfigure(0, minsize=self._sc(300))
                card.grid_columnconfigure(1, weight=1)
                heading = tk.Label(card, text=sub, anchor="w", bg=self._c["card"], fg=self._c["accent"], font=self._font_bold, cursor="hand2")
                heading.grid(row=0, column=0, columnspan=2, sticky="w", padx=self._sc(10), pady=(self._sc(6), self._sc(2)))
                divider = None
                if sub in REORDER_BY_LOCK:
                    divider = tk.Label(card, text=tr("Not used with the current settings"), anchor="w", bg=self._c["card"], fg="#7a7a7a", font=self._font)
                sub_info = {"label": heading, "outer": wrap, "keys": [], "title": sub, "suffix": "", "category": category, "group": group, "divider": divider,
                            "display": sub_heading(sub)}
                if category:
                    next(c for c in self._cats if c["title"] == category)["subs"].append(sub_info)
                heading.bind("<Button-1>", lambda _e, si=sub_info: self._toggle_sub(si))
                self._set_sub_text(sub_info)
                self._subheads.append(sub_info)
                current_sub, row, card_row = sub, row + 1, 1
            parent, prow = (card, card_row) if sub is not None else (container, row)
            self._row_parent = parent
            name_label = self._row_label(parent, key, info, self._c["card"] if sub is not None else None)
            name_label.grid(row=prow, column=0, padx=self._sc(10 if sub is not None else 5), pady=self._sc(1), sticky="w")
            var = self.vars.get(key)
            if var is None:
                var = tk.StringVar(value=value)
                var.trace_add("write", lambda *_a, k=key: self._on_edit(k))
            widget = self._build_choice_widget(key, var, info.get("widget") if info else None)
            if widget is None:
                widget = tk.Entry(
                    parent, textvariable=var, bg=self._c["entry"], fg=self._c["text"], insertbackground=self._c["text"],
                    relief="flat", highlightthickness=self._sc(1), highlightbackground=self._c["border"],
                    highlightcolor=self._c["focus"], font=self._c["font"],
                )
                widget.grid(row=prow, column=1, padx=self._sc(5), pady=self._sc(2), sticky="ew", ipady=self._sc(2))
                outer = None
            elif hasattr(widget, "_mark"):
                widget.grid(row=prow, column=1, padx=5, pady=2, sticky="w")
                outer = None
            else:
                # widgets whose children fill the whole frame (step fields, multi-choice) get an outer frame for the yellow "changed" border:
                # a border on the widget itself would be covered by its own children
                outer = ctk.CTkFrame(parent, fg_color="transparent", border_width=2, border_color=self._c["card"], corner_radius=4)
                outer.grid(row=prow, column=1, padx=3, pady=2, sticky="w")
                widget.grid(in_=outer, row=0, column=0, padx=5, pady=5, sticky="w")
                widget.lift()
                widget._mark = outer
            self.vars[key], self.entries[key] = var, widget
            self._rows[key] = {"label": name_label, "widget": widget, "outer": outer, "sub": sub_info if sub is not None else None, "info": info}
            if sub is not None:
                sub_info["keys"].append(key)
                card_row += 1
            else:
                row += 1
            built += 1
            if built % ROW_CHUNK == 0:
                yield      # (a deferred menu is built in small steps; the caller goes on with the next step or builds the rest at once)
        self._apply_group_state(group)
        self._row_parent = previous_parent

    def _advance_build(self, group: str, steps: int | None = None) -> bool:
        """Run the build of a deferred menu: all of it, or `steps` steps of ROW_CHUNK rows. True when the rows of the menu are complete."""
        pending = self._pending_groups.get(group)
        if pending is None:
            return True
        gen = self._running_builds.get(group)
        if gen is None:
            items, container, has_preview = pending
            self._built_before[group] = set(self.entries)
            gen = self._running_builds[group] = self._build_group_rows(group, items, container, has_preview)
        busy, self._busy = self._busy, True      # (building a row must not count as an edit)
        done, count = False, 0
        try:
            with lazy_layout():
                while steps is None or count < steps:
                    try:
                        next(gen)
                    except StopIteration:
                        done = True
                        break
                    count += 1
        finally:
            self._busy = busy
            self._row_parent = self.table
        return done

    def _complete_build(self, group: str, refilter: bool):
        """The rows of a deferred menu are all there: derived rows follow the rows they combine, changed rows are marked, locks and options apply."""
        self._pending_groups.pop(group, None)
        self._running_builds.pop(group, None)
        before = self._built_before.pop(group, set())
        for key in set(self.entries) - before:
            deps = getattr(self.entries[key], "_derived_deps", None)
            if deps:
                for pid in deps:
                    if pid in self.vars:
                        self.vars[pid].trace_add("write", lambda *_a, w=self.entries[key], k=key: (w._refresh(), self._paint_mark(k)))
                self.entries[key]._refresh()
            self._paint_mark(key)
        self._refresh_vf_preview()
        self._refresh_availability()      # locks and greyed-out options of the new rows
        if refilter:
            self._apply_filter()      # folded sub-groups and an active filter apply to the new rows, too

    def _build_pending(self, group: str, refilter: bool = False):
        """Build a deferred menu now (its tab was opened, a filter needs its rows, or the table is put away)."""
        if group not in self._pending_groups:
            return
        self._advance_build(group)
        self._complete_build(group, refilter)

    def _schedule_build(self, delay: int = 60):
        """Build the deferred menus one after the other in small steps in the background (the window stays usable)."""
        if self._build_job is None and self._pending_groups:
            self._build_job = self.after(delay, self._build_step)

    def _build_step(self):
        self._build_job = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        for group, _title in GROUPS:
            if group in self._pending_groups:
                if self._advance_build(group, steps=1):
                    self._complete_build(group, refilter=True)
                break
        self._schedule_build(15)

    def _cancel_build(self):
        """Stop the background build (its next step)."""
        if self._build_job is not None:
            with contextlib.suppress(tk.TclError, ValueError):
                self.after_cancel(self._build_job)
            self._build_job = None

    def _finish_build(self):
        """Build every deferred menu now (before the table is put away, and in the tests)."""
        self._cancel_build()
        for group, _title in GROUPS:
            if group in self._pending_groups:
                self._build_pending(group)

    def _display_flags(self) -> list[int] | None:
        """The values of ALL 00175 as numbers (None when the file has no such row or it does not hold numbers)."""
        var = self.vars.get(DISPLAY_FLAGS_ID)
        if var is None:
            return None
        try:
            return [int(v) for v in var.get().split(",")]
        except ValueError:
            return None

    def _field_flags(self) -> dict[str, bool]:
        """State of the elements switched by a field of another row (MONITOR_FIELDS); elements whose row is missing are left out."""
        result = {}
        for key, (ident, pos) in MONITOR_FIELDS.items():
            var = self.vars.get(ident)
            values = var.get().split(",") if var is not None else []
            if pos < len(values):
                result[key] = values[pos] != "0"
        return result

    def _write_display_flags(self, changes: dict[str, bool]):
        """Show / hide connected display elements in the file (one undo step)."""
        for key, on in changes.items():
            if key in MONITOR_FIELDS:
                ident, pos = MONITOR_FIELDS[key]
                var = self.vars.get(ident)
                if var is not None:
                    values = var.get().split(",")
                    if pos < len(values) and values[pos] != ("1" if on else "0"):
                        values[pos] = "1" if on else "0"
                        var.set(",".join(values))
        flags = self._display_flags()
        if flags is None:
            self._refresh_vf_preview()
            return
        new = list(flags)
        for key, on in changes.items():
            index = MONITOR_FLAGS.get(key)
            if index is not None and index < len(new):
                for i in (index, *MONITOR_FLAG_ALSO.get(key, ())):
                    if i < len(new):
                        new[i] = MONITOR_FLAG_ON.get(key, 0) if on else MONITOR_FLAG_OFF.get(key, 1)
        if new != flags:
            self.vars[DISPLAY_FLAGS_ID].set(",".join(str(v) for v in new))
            self._refresh_vf_preview()       # elements that share a switch (Focus Position and its bar) follow

    def _refresh_vf_preview(self):
        """After undo / redo / loading: the connected check boxes show the state of the file."""
        panel = getattr(self, "_vf_panel", None)
        flags = self._display_flags()
        if panel is None:
            return
        try:
            for key, index in MONITOR_FLAGS.items():
                if flags is not None and index < len(flags):
                    on = flags[index] != MONITOR_FLAG_OFF.get(key, 1)
                    if panel.monitor_vars[key].get() != on:
                        panel.monitor_vars[key].set(on)
                    self._monitor_visible[key] = on
            for key, on in self._field_flags().items():
                if panel.monitor_vars[key].get() != on:
                    panel.monitor_vars[key].set(on)
                self._monitor_visible[key] = on
            panel.monitor.markers = self._marker_state()
            self._update_monitor_locks(panel)
            panel.monitor.redraw()
        except tk.TclError:
            pass

    def _marker_state(self) -> dict | None:
        """State of VF > Marker for the preview (None when the file has no such rows). The master switch Setting hides all markers (assumption)."""
        if "00074" not in self.vars or "00075" not in self.vars:
            return None

        def first(ident, default="0"):
            var = self.vars.get(ident)
            return var.get().split(",")[0] if var is not None else default

        def number(ident, default=0):
            try:
                return int(first(ident, str(default)))
            except ValueError:
                return default

        aspect_on = first("00080") == "1"
        return {
            "on": first("00074") == "1",
            "color": MARKER_COLORS.get(first("00510"), "#ffffff"),
            "safety": number("00079") / 100000 if first("00078") == "1" else 0,
            "aspect": MARKER_ASPECTS.get(first("00082")) if aspect_on else None,
            "aspect_style": "mask" if first("00081") == "1" else "line",
            "mask": max(0, min(15, number("00083"))),
            "aspect_safety": number("00085") / 100000 if first("00084") == "1" else 0,
            "full": first("00360") == "1",
            "user_box": (number("00324"), number("00325"), number("00326"), number("00327")) if first("00323") == "1" else None,
        }

    def _update_monitor_locks(self, panel):
        """Check boxes whose element depends on another one (Focus Area Marker needs Focus Assist Indicator) are greyed out while it is off."""
        for key, need in MONITOR_REQUIRES.items():
            box = panel.monitor_boxes.get(key)
            if box is not None:
                box.configure(state="normal" if panel.monitor_vars[need].get() else "disabled")

    def _build_vf_preview(self, parent) -> tk.Frame:
        """Panel of the VF tab: compact check boxes for the display elements and, below, the virtual monitor of the camera with the
        elements that are switched on. Until the IDs of VF > Display On/Off are decoded the choices are only a preview (not stored in the file)."""
        if not hasattr(self, "_monitor_visible"):
            self._monitor_visible = {e[0]: e[0] not in MONITOR_DEFAULT_OFF for e in MONITOR_ELEMENTS}
        flags = self._display_flags()
        if flags is not None:
            for key, index in MONITOR_FLAGS.items():
                if index < len(flags):
                    self._monitor_visible[key] = flags[index] != MONITOR_FLAG_OFF.get(key, 1)      # the file wins over the preview state
        self._monitor_visible.update(self._field_flags())
        panel = tk.Frame(parent, bg=self._c["bg"])
        head = tk.Frame(panel, bg=self._c["bg"])
        head.pack(fill="x")
        tk.Label(head, text=tr("Display preview"), anchor="w", bg=self._c["bg"], fg=self._c["accent"], font=self._font_bold).pack(side="left", padx=self._sc(5))
        info = InfoLabel(head)
        info.set_info(tr("The check boxes are connected to the file (VF > Display On/Off, Marker > Center Marker). The elements are shown with example values at their places on the camera monitor; the markers of VF > Marker are drawn over them."))
        info.pack(side="left", padx=self._sc(4))
        boxes = tk.Frame(panel, bg=self._c["bg"])
        monitor = MonitorPreview(panel, self._sc(760), "#6b6b6b", self._monitor_visible)
        variables = {}
        boxes_by_key = {}

        def set_all(on: bool):
            for key, var in variables.items():
                var.set(on)
                monitor.visible[key] = on
            monitor.redraw()
            self._write_display_flags({key: on for key in (*MONITOR_FLAGS, *MONITOR_FIELDS)})
            self._update_monitor_locks(panel)

        def toggled(key, var):
            monitor.set_visible(key, var.get())
            if key in MONITOR_FLAGS or key in MONITOR_FIELDS:
                self._write_display_flags({key: var.get()})
            self._update_monitor_locks(panel)

        for text, value in ((tr("All on"), True), (tr("All off"), False)):
            ctk.CTkButton(head, text=text, width=self._tr_width(text, 80), height=24, command=lambda v=value: set_all(v)).pack(side="left", padx=self._sc(4))
        columns = 5
        for i, (key, label, *_rest) in enumerate(MONITOR_ELEMENTS):
            var = tk.BooleanVar(value=self._monitor_visible.get(key, True))
            variables[key] = var
            box = ctk.CTkCheckBox(boxes, text=label, variable=var, checkbox_width=18, checkbox_height=18,
                                  command=lambda k=key, v=var: toggled(k, v))
            boxes_by_key[key] = box
            box.grid(row=i // columns, column=i % columns, sticky="w", padx=self._sc(8), pady=self._sc(2))
        boxes.pack(fill="x", pady=(self._sc(4), self._sc(6)))
        monitor.pack(pady=(0, self._sc(4)))
        monitor.markers = self._marker_state()
        panel.monitor, panel.monitor_vars, panel.monitor_boxes = monitor, variables, boxes_by_key      # for the tests
        self._update_monitor_locks(panel)
        self._vf_panel = panel

        def relayout(available: int):
            """A narrow window gets a smaller picture and fewer check boxes per line."""
            width = max(self._sc(300), min(self._sc(760), available - self._sc(12)))
            if width != int(monitor.cget("width")):
                monitor.configure(width=width, height=round(width / MONITOR_ASPECT))
                monitor.redraw()
            widths = [box.winfo_reqwidth() + self._sc(16) for box in boxes_by_key.values()]
            per = 1
            for count in range(columns, 1, -1):      # the most columns whose widest boxes (every column as wide as its widest box) fit
                if sum(max(widths[c::count]) for c in range(count)) <= available:
                    per = count
                    break
            for i, box in enumerate(boxes_by_key.values()):
                box.grid(row=i // per, column=i % per, sticky="w", padx=self._sc(8), pady=self._sc(2))

        panel._relayout = relayout
        self._add_reflow(panel)
        return panel

    def _table_header(self):
        """Header controls for the profile that is shown (type, model, locks)."""
        self.var_kind.set(self.kind.upper())
        self.var_model.set(self.scene.model)
        self.menu_model.configure(state="normal" if self.session and self.scene.model in MODELS else "disabled")
        self.seg_kind.configure(state="normal" if self.session and self._kinds_reachable() else "disabled")
        self.menu_model.configure(state="normal" if self.session and self.scene.model in MODELS else "disabled")
        self._update_lock_marks()

    def _table_footer(self):
        """Everything around the table that depends on the file: clip row, filter, buttons, checksum, status line."""
        s = self.scene
        self._busy = True
        self._update_clip_row()
        self._apply_filter()
        self.btn_save.configure(state="normal")
        self.btn_save_as.configure(state="normal")
        self.btn_import.configure(state="normal")
        self.btn_compare.configure(state="normal")
        self.lbl_sum.configure(
            text=tr("Checksum OK") if s.checksum_ok else tr("Checksum WRONG"),
            text_color="#4caf50" if s.checksum_ok else "#e57373",
        )
        self.lbl_status.configure(text=f"…\\{s.path.parent.name}\\{self._file_label()}" if s.path else "")
        self._bars_changed()
        self._busy = False
        self._update_history_buttons()

    def _menu_width(self, labels: list[str], minimum: int) -> int:
        """Width of a dropdown (unscaled pixels) that shows the longest of the labels completely."""
        if not labels:
            return minimum
        return max(minimum, round(self._font.measure(max(labels, key=len)) / self._scale) + 56)

    def _row_label(self, container, key: str, info: dict | None, bg: str | None = None) -> "RowLabel":
        """Name of a row: decoded text (with status) and the ID in grey brackets behind it; rows without a name show the ID."""
        if info and SHOW_RAW_VALUES:
            text = info["name"] + (f" [{tr_status(info.get('status'))}]" if info.get("status") != "confirmed" else "")
            ident = f"({key})"
        elif info:
            text = f"{key}  {info['name']}" + (f" [{tr_status(info.get('status'))}]" if info.get("status") != "confirmed" else "")
            ident = ""
        else:
            text, ident = key, ""
        label = RowLabel(container, text, ident, bg or self._c["bg"], self._c["label"], self._c["font"], self._sc(235 if ident else 300))
        if info and info.get("help"):
            for part in (label, label.name, label.ident):
                Tooltip(part, info["help"], delay=HELP_DELAY)
        return label

    def _ensure_built(self, group: str):
        """Build the rows of a block that was left unbuilt while it was collapsed."""
        if group in self._pending_groups:
            self._build_pending(group, refilter=True)
        if group not in self._lazy_groups:
            return
        self._lazy_groups.discard(group)
        container = self._groups[group]["container"]
        row = container.grid_size()[1]      # after the rows that were built at once
        for key in self._groups[group]["keys"]:
            if not self._rows[key].get("lazy"):
                continue
            var = self.vars[key]
            name_label = self._row_label(container, key, None)
            name_label.grid(row=row, column=0, padx=self._sc(5), pady=self._sc(1), sticky="w")
            changed = var.get() != self.original.get(key)
            widget = tk.Entry(
                container, textvariable=var, bg=self._c["entry"], fg=self._c["text"], insertbackground=self._c["text"],
                relief="flat", highlightthickness=self._sc(1), highlightbackground=CHANGED_COLOR if changed else self._c["border"],
                highlightcolor=self._c["focus"], font=self._c["font"],
            )
            widget.grid(row=row, column=1, padx=self._sc(5), pady=self._sc(2), sticky="ew", ipady=self._sc(2))
            self.entries[key] = widget
            self._rows[key].update({"label": name_label, "widget": widget, "lazy": False})
            row += 1

    def _current_tab(self) -> str | None:
        """The selected tab; a file without that block (SCENE files have no Audio) shows the first block it has."""
        if self._tab in self._groups:
            return self._tab
        return next((g for g, _t in self._group_order() if g in self._groups), None)

    def _group_order(self) -> list:
        """The tabs in order: in a user menu file the User tab comes first (the other menus are empty there), otherwise it is not shown at all."""
        if self.kind == "user":
            return sorted(GROUPS, key=lambda g: g[0] != "user")
        return [g for g in GROUPS if g[0] != "user"]

    def _apply_group_state(self, group: str):
        info = self._groups[group]
        info["header"].configure(text=f"{GROUP_ICONS[group]}  {info['title']}   ({info['count']})")
        if group == self._current_tab():
            info["container"].grid()
        else:
            info["container"].grid_remove()

    def _tab_labels(self) -> dict[str, str]:
        """Text of the tabs: icon, block name and (with a file) the number of its parameters (while a filter is active: of those that match)."""
        labels = {}
        for group, title in self._group_order():
            info = self._groups.get(group)
            count = (info["visible"] if self._filter_active() else info["count"]) if info else None
            labels[group] = f"{GROUP_ICONS[group]}  {tr(title)}" + (f"  ({count})" if count else "")
        return labels

    def _refresh_tabs(self):
        labels = self._tab_labels()
        if list(labels.values()) != list(getattr(self, "_tab_values", [])):
            self.seg_tabs.configure(values=list(labels.values()))
            self._tab_values = list(labels.values())
        self.jump_buttons = {group: self.seg_tabs._buttons_dict[label] for group, label in labels.items()}
        for group, button in self.jump_buttons.items():       # SCENE files have no Audio / Miscellaneous parameters: their tabs are greyed out
            button.configure(state="normal" if group in self._groups else "disabled")
            if not hasattr(button, "_help_tip"):      # (a button is new whenever the labels change)
                button._help_tip = Tooltip(button, self._tab_help(group), delay=HELP_DELAY)
        tab = self._current_tab()
        if tab:
            self.seg_tabs.set(labels[tab])

    @staticmethod
    def _tab_help(group: str) -> str:
        """What a tab of the main menus holds (explanation as a tooltip)."""
        texts = {
            "system": tr("System menu of the camera: country (NTSC/PAL), base setting and recording format, assignable buttons and dial, lens, clock, language, alarms and the other basic setup."),
            "camera": tr("Camera menu: ISO/gain, ND filter, auto exposure, focus, shutter, color bars, noise suppression, flicker reduce and SteadyShot."),
            "paint": tr("Paint menu: the picture look (white balance, black, gamma, knee, detail, skin detail, matrix). These settings are also stored in SCENE files; they are greyed out while the camera is in Cine EI mode."),
            "audio": tr("Audio menu: the audio inputs (channel select, wind filter, levels, limiter, AGC) and outputs (monitor, headphones, alarm)."),
            "video": tr("Video menu: the video outputs (SDI, HDMI), their settings and display, and the monitor LUT."),
            "vf": tr("VF menu: viewfinder markers, zebra, peaking and the viewfinder setting, with a picture of the camera monitor that shows the display elements."),
            "tcub": tr("TC/UB menu: timecode, its display, user bits and the timecode output on HDMI."),
            "recording": tr("Recording menu: slow and quick motion, interval recording and simultaneous recording."),
            "media": tr("Media menu: how clips are named (auto naming, camera ID, reel number, title prefix, number set)."),
            "file": tr("File menu: the clip and scene file settings of the camera."),
            "user": tr("The 20 slots of the camera's user menu with the menu items you put there and the sub-elements chosen for each item."),
            "unknown": tr("Parameters whose meaning is not known yet. They show raw values and are written back unchanged."),
        }
        return texts.get(group, "")

    def _on_tab(self, value: str):
        group = next((g for g, label in self._tab_labels().items() if label == value), None)
        if group:
            self.jump_to(group)

    # -- search and filter ------------------------------------------------------ #
    def _filter_active(self) -> bool:
        return bool(self.var_search.get().strip() or self.var_changed.get() or self.var_known.get())

    def _schedule_filter(self):
        if self._filter_job is not None:
            self.after_cancel(self._filter_job)
        self._filter_job = self.after(FILTER_DELAY_MS, self._apply_filter)

    def _clear_filter(self):
        self.var_search.set("")
        self.var_changed.set(False)
        self.var_known.set(False)
        self._apply_filter()

    def _row_matches(self, key: str, tokens: list[str], changed_only: bool, known_only: bool) -> bool:
        info = self._rows[key]["info"]
        if known_only and info is None:
            return False
        if changed_only and self.vars[key].get() == self.original.get(key):
            return False
        if tokens:
            sub = info.get("subgroup", "") if info else ""
            haystack = f"{key} {info['name'] if info else ''} {info.get('status', '') if info else ''} {sub} {self.vars[key].get()}".lower()
            return all(t in haystack for t in tokens)
        return True

    def _apply_filter(self):
        """Show only the matching parameters (blocks with matches are opened while a filter is active)."""
        self._spare_window_objects()
        if self._filter_job is not None:
            try:
                self.after_cancel(self._filter_job)
            except ValueError:
                pass
            self._filter_job = None
        if not self.scene:
            return
        tokens = self.var_search.get().strip().lower().split()
        changed_only, known_only = self.var_changed.get(), self.var_known.get()
        active = bool(tokens or changed_only or known_only)
        if active:
            self._finish_build()      # a filter looks at the rows of every menu
            for group in list(self._lazy_groups):
                self._ensure_built(group)
        shown_keys: set[str] = set()
        for group, info in self._groups.items():
            visible = 0
            for key in info["keys"]:
                row = self._rows[key]
                if row.get("lazy"):
                    visible += 1       # not built yet (collapsed block, no filter): nothing to show or hide
                    continue
                sub = row["sub"]
                show = self._row_matches(key, tokens, changed_only, known_only) if active else not (sub and (sub["title"] in self._sub_collapsed or sub.get("category") in self._cat_collapsed))
                if row["info"] and row["info"].get("covered_by") and not (tokens and show):
                    show = False   # part of a combined dropdown (e.g. Gamma Category): visible only when searched for explicitly
                for widget in (row["label"], row.get("outer") or row["widget"]):
                    widget.grid() if show else widget.grid_remove()
                if show:
                    visible += 1
                    shown_keys.add(key)
            info["visible"] = visible
            if active:
                count_text = tr("{n} of {total}").format(n=visible, total=info["count"])      # no nested quotes in the f-string (Python < 3.12)
                info["header"].configure(text=f"▼   {GROUP_ICONS[group]}  {info['title']}   ({count_text})")
                for part in (info["sep"], info["header"], info["container"]):
                    if part is not None:
                        part.grid() if visible else part.grid_remove()
            else:
                if info["sep"] is not None:
                    info["sep"].grid_remove()
                info["header"].grid_remove()
                self._apply_group_state(group)
        for sub in self._subheads:
            hidden = (active and not any(k in shown_keys for k in sub["keys"])) or (not active and sub.get("category") in self._cat_collapsed)
            sub["outer"].grid_remove() if hidden else sub["outer"].grid()
        for cat in self._cats:
            shown = any(k in shown_keys for sub in cat["subs"] for k in sub["keys"]) if active else True
            for part in (cat["sep"], cat["label"]):
                part.grid() if shown else part.grid_remove()
            self._set_cat_text(cat)
        total = sum(1 for row in self._rows.values() if not (row["info"] and row["info"].get("covered_by")))   # rows of combined dropdowns are not listed
        self.lbl_filter.configure(text=tr("{n} of {total}").format(n=len(shown_keys) if active else total, total=total))
        self._bars_changed()
        for sub in self._subheads:
            self._set_sub_text(sub)      # with a filter the headings carry the menu name
            if sub.get("divider") is not None:
                self._reorder_sub(sub)
        self._refresh_tabs()

    def _set_sub_text(self, sub: dict):
        arrow = "▶" if sub["title"] in self._sub_collapsed else "▼"
        name = sub_heading(sub["title"], with_menu=True) if self._filter_active() else sub.get("display", sub["title"])      # a filter lists several menus: then with the menu name
        sub["label"].configure(text=f"{arrow}  {name}{sub['suffix']}")

    def _set_cat_text(self, cat: dict):
        arrow = "▶" if cat["title"] in self._cat_collapsed and not self._filter_active() else "▼"
        cat["label"].configure(text=f"{arrow}  {cat['title']}")

    def _toggle_cat(self, cat: dict):
        if self._filter_active():
            return   # matches stay visible while a filter is active
        self._cat_collapsed ^= {cat["title"]}
        self._apply_filter()

    def _toggle_sub(self, sub: dict):
        if self._filter_active():
            return   # matches stay visible while a filter is active
        self._sub_collapsed ^= {sub["title"]}
        for sinfo in self._subheads:
            if sinfo["title"] == sub["title"]:
                self._set_sub_text(sinfo)
        self._apply_filter()
        if sub["title"] not in self._sub_collapsed:
            self._reveal_sub(sub)

    def _reveal_sub(self, sub: dict):
        """After opening a sub-group: if its rows do not fit into the visible part, its heading moves to the top edge so that as many new rows as possible are shown."""
        self.update_idletasks()
        canvas = self.table._parent_canvas
        outer = sub["outer"]
        if not outer.winfo_manager():
            return
        top_of_view = canvas.yview()[0] * max(1, self.table.winfo_height())
        y, widget = 0, outer
        while widget is not self.table:
            y += widget.winfo_y()
            widget = widget.master
        if y < top_of_view or y + outer.winfo_height() > top_of_view + canvas.winfo_height():
            canvas.yview_moveto(max(0.0, (y - self._sc(6)) / max(1, self.table.winfo_height())))

    def _tab_folds(self):
        """The categories and sub-groups of the shown tab: expand / collapse all act on these only."""
        tab = self._current_tab()
        return [c for c in self._cats if c["group"] == tab], [sub for sub in self._subheads if sub["group"] == tab]

    def expand_all(self):
        """Open every category and sub-group of the shown tab; the position (in pixels) stays where it was."""
        if not self.scene:
            return
        cats, subs = self._tab_folds()
        canvas = self.table._parent_canvas
        top = canvas.yview()[0] * max(1, self.table.winfo_height())
        self._cat_collapsed -= {cat["title"] for cat in cats}
        self._sub_collapsed -= {sub["title"] for sub in subs}
        self._after_fold_change()
        self.update_idletasks()
        canvas.yview_moveto(top / max(1, self.table.winfo_height()))

    def collapse_all(self):
        """Close every category and sub-group of the shown tab; the content shrinks, so the view goes back to the top (no empty area)."""
        if not self.scene:
            return
        cats, subs = self._tab_folds()
        self._cat_collapsed |= {cat["title"] for cat in cats}
        self._sub_collapsed |= {sub["title"] for sub in subs}
        self._after_fold_change()
        self.update_idletasks()
        self.table._parent_canvas.yview_moveto(0)

    def _after_fold_change(self):
        for cat in self._cats:
            self._set_cat_text(cat)
        for sub in self._subheads:
            self._set_sub_text(sub)
        self._apply_filter()

    def jump_to(self, group: str):
        """Show a block: without a filter its tab is selected (only that block is in the table), with a filter the table scrolls to its header."""
        self._spare_window_objects()
        if not self.scene or group not in self._groups:
            return
        if self._filter_active():
            self._scroll_group_to_top(group)
            return
        if group == self._current_tab():
            return
        canvas = self.table._parent_canvas
        self._tab_scroll[self._current_tab()] = canvas.yview()[0] * max(1, self.table.winfo_height())      # remember where the old tab was scrolled to
        self._tab = group
        self._ensure_built(group)
        self._apply_filter()
        self.update_idletasks()
        canvas.yview_moveto(self._tab_scroll.get(group, 0) / max(1, self.table.winfo_height()))

    def _scroll_group_to_top(self, group: str):
        """Scroll the table so that the header of a block is at the top edge."""
        header = self._groups[group]["header"]
        if not header.winfo_manager():
            return      # the block has no match for the current filter
        self.update_idletasks()
        total = max(1, self.table.winfo_height())
        self.table._parent_canvas.yview_moveto(max(0.0, (header.winfo_y() - self._sc(4)) / total))

    def _toggle_group(self, group: str):
        if self._filter_active():
            return   # blocks with matches stay open while a filter is active
        self._collapsed[group] = not self._collapsed.get(group, group in DEFAULT_COLLAPSED)
        if not self._collapsed[group]:
            self._ensure_built(group)
        self._apply_group_state(group)

    def _build_choice_widget(self, key: str, var: tk.StringVar, spec: dict | None):
        """Dropdown row for enumerable parameters; None if the value does not fit the spec."""
        if not spec:
            return None
        if spec["type"] == "stepfields":
            return self._build_step_widget(var, spec)
        if spec["type"] == "multichoice":
            return self._build_multichoice_widget(key, var, spec)
        if spec["type"] == "counter":
            return self._build_counter_widget(var, spec)
        if spec["type"] == "hexbytes":
            return self._build_hexbytes_widget(var, spec)
        if spec["type"] == "derived":
            return self._build_derived_widget(key, var, spec)
        if spec["type"] == "checkbox":
            return self._build_checkbox_widget(var, spec)
        if spec["type"] == "axis_pairs":
            return self._build_axis_widget(var, spec)
        fields = spec["fields"] if spec["type"] == "fields" else [{"index": None, "choices": spec["choices"]}]
        fields = [f for f in fields if self.scene.model in f.get("models", [self.scene.model])]      # a field can exist on one model only (the Mk1 has six assignable buttons, the Mk2 ten)
        parts = var.get().split(",")
        if any(f["index"] is not None and f["index"] >= len(parts) for f in fields) or len(parts) < spec.get("min_fields", 0):
            return None       # another camera model stores a different shape: the plain text field is shown

        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        menu_row = self._marked_row(frame)   # the "changed" frame goes around the controls only, not around the notes below
        menus: list = []
        flow: list = []      # the controls of the row in order: they wrap into the next line when the window is narrow (see flow_layout)

        def put(widget):
            """A control of the row: side by side first, `flow_layout` puts it into place when the width of the window is known."""
            flow.append(widget)
            widget.pack(side="left", padx=(0, 6))

        def current(idx):
            raw = var.get()
            return (raw.split(",")[idx] if idx is not None else raw).strip()

        def field_cell(f):
            """Parent of one control; with "show_labels" every control gets its caption above it."""
            if not spec.get("show_labels"):
                return menu_row
            cell = ctk.CTkFrame(menu_row, fg_color="transparent")
            put(cell)
            ctk.CTkLabel(cell, text=f["label"], text_color="gray").pack()
            return cell

        def dynamic_choices(f):
            """Choices that depend on another parameter (the shutter speed list depends on the frame rate of the recording format)."""
            by = f["choices_by"]
            vals = [self._field_value(by["id"], i) for i in by["fields"]]
            name = by["sets"].get(",".join(v or "" for v in vals))
            return {k: with_raw(v, k) for k, v in by["lists"].get(name, {}).items()}

        def make_menu(f):
            idx = f["index"]
            only = f.get("only_models", {})
            if "choices_by" in f:
                choices = dynamic_choices(f)
            else:
                choices = {k: with_raw(v, k) for k, v in f["choices"].items() if self.scene.model in only.get(k, [self.scene.model])}
            labels = list(choices.values())
            cur = current(idx)
            if cur not in choices:
                labels.append(tr("{value} (unknown)").format(value=cur))
            readonly = spec.get("readonly", False)
            cell = field_cell(f)
            pair = onoff_labels(f["choices"]) if ("choices_by" not in f and not readonly and not f.get("only_models")) else None
            if pair:
                menu = OnOffBox(cell, choices[pair[0]], choices[pair[1]], text=f.get("label", "") if (len(fields) > 1 and not spec.get("show_labels")) else "")
            else:
                menu = ctk.CTkOptionMenu(cell, values=labels, width=self._menu_width(list(f.get("choices", {}).values()) + labels, f.get("width", 190)), dynamic_resizing=False,
                                         state="disabled" if readonly else "normal")
            menu.set(choices.get(cur, tr("{value} (unknown)").format(value=cur)))

            def pick(label):
                new = next((k for k, v in choices.items() if v == label), None)
                if new is None:
                    return
                self._last_key = None   # every dropdown choice is its own undo step (only typing is merged)
                old = current(idx)
                # values this choice is going to replace belong to the choice that is left: remember them
                remembered = (spec.get("remember") or {}).get(new)
                if remembered and old != new:
                    self._stash[(key, old)] = {pid: self.vars[pid].get() for pid in remembered if pid in self.vars}
                if idx is None:
                    var.set(new)
                else:
                    items = var.get().split(",")
                    lead = items[idx][: len(items[idx]) - len(items[idx].lstrip())]
                    items[idx] = lead + new
                    var.set(",".join(items))
                # values the camera changes by itself with this choice (taken from sample files) ...
                self._apply_companions(key, spec.get("companions", {}).get(new))
                if spec.get("area_format") and old != new:
                    self._switch_area_format(key, spec["area_format"], new)      # NTSC <-> PAL: the frame rate of the recording format follows
                # ... and the values of the last time this choice was active come back
                if old != new and (key, new) in self._stash:
                    self._set_values(key, self._stash[(key, new)])

            def on_box(label=None):
                if label is not None:       # called with a label like a dropdown (the tests do this)
                    menu.set(label)
                pick(menu.label())

            menu.configure(command=on_box if pair else pick)
            if cell is menu_row:
                put(menu)
            else:
                menu.pack()
            menu._enabled_when = f.get("enabled_when")   # e.g. the preset is only selectable while the preset matrix is On
            menu._field_spec = f
            menus.append((menu, idx, choices))

        ecs_entries: list = []

        def make_ecs(f):
            """ECS frequency in Hz: the file stores the exposure as a line count v = floor(L - L * r / f) (L total lines, r frame rate)."""
            idx, ecs = f["index"], f["ecs"]
            cell = field_cell(f)
            entry = ctk.CTkEntry(cell, width=f.get("width", 100), justify="center")
            if cell is menu_row:
                put(entry)
            else:
                entry.pack()
            entry._enabled_when = f.get("enabled_when")

            def rate():
                key = ",".join(self._field_value(ecs["id"], i) or "" for i in ecs["fields"])
                return ecs["rates"].get(key)        # [total lines, frame rate]: only for the frame rates checked against files

            def shown():
                r = rate()
                try:
                    v = int(current(idx))
                except ValueError:
                    return ""
                if not r or v >= r[0]:
                    return ""
                return f"{r[0] * r[1] / (r[0] - v - 0.5):.2f}"      # the file holds a whole line count: the frequency is only known within 0.1 %, the middle of the interval is shown

            def show():
                state = str(entry.cget("state"))
                entry.configure(state="normal")
                entry.delete(0, "end")
                entry.insert(0, shown())
                if state == "disabled":
                    entry.configure(state="disabled")

            def commit(_event=None):
                r = rate()
                try:
                    hz = float(entry.get().replace(",", "."))
                except ValueError:
                    show()
                    return
                if r:
                    hz = max(r[1], min(ecs.get("max", 8000), hz))
                    v = max(0, int(r[0] - r[0] * r[1] / hz))
                    items = var.get().split(",")
                    lead = items[idx][: len(items[idx]) - len(items[idx].lstrip())]
                    items[idx] = lead + str(v)
                    self._last_key = None
                    var.set(",".join(items))
                show()

            entry.bind("<Return>", commit)
            entry.bind("<FocusOut>", commit)
            entry.commit = commit       # the tests commit directly
            entry._show = show
            ecs_entries.append(entry)
            show()

        for f in fields:
            (make_ecs if "ecs" in f else make_menu)(f)

        def availability():
            for menu, idx, choices in menus:
                dyn = getattr(menu, "_field_spec", {})
                if "choices_by" in dyn:
                    new = dynamic_choices(dyn)
                    if new != choices:
                        choices.clear()
                        choices.update(new)
                        menu.set(choices.get(current(idx), tr("{value} (unknown)").format(value=current(idx))))
                cur = current(idx)
                labels = list(choices.values()) + ([] if cur in choices else [tr("{value} (unknown)").format(value=cur)])
                disabled = {}
                for k, v in choices.items():
                    ok, reason = self._option_state(spec.get("requires", {}).get(k))
                    if not ok:
                        disabled[v] = reason
                if isinstance(menu, OnOffBox):
                    menu.blocked = disabled.get(menu.off_label if menu._check_state else menu.on_label, "")      # the state it could switch to is not possible
                    menu.set_blocked(menu.blocked, False)
                else:
                    self._fill_menu(menu, labels, disabled)
                rule = getattr(menu, "_enabled_when", None)
                if rule and not hasattr(menu, "_state_before_lock"):      # a row lock (greyed row) has priority
                    blocked = isinstance(menu, OnOffBox) and menu.blocked
                    set_state(menu, "normal" if current(rule["field"]) in rule["in"] and not blocked else "disabled")
            for entry in ecs_entries:
                rule = entry._enabled_when
                if rule and not hasattr(entry, "_state_before_lock"):
                    entry.configure(state="normal" if current(rule["field"]) in rule["in"] else "disabled")
                entry._show()

        def refresh():
            availability()
            for menu, idx, choices in menus:
                cur = current(idx)
                menu.set(choices.get(cur, tr("{value} (unknown)").format(value=cur)))

        def warning() -> str:
            for _menu, idx, choices in menus:
                cur = current(idx)
                ok, reason = self._option_state(spec.get("requires", {}).get(cur))
                if not ok:
                    return f"{choices.get(cur, cur)}: {reason}"
            return ""

        frame._refresh = refresh
        frame._availability = availability
        frame._warning = warning
        raw = ctk.CTkLabel(menu_row, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray")
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        single = len(menus) + len(ecs_entries) == 1      # one control: the info symbol sits in its row (before the raw value); several: below the row
        if spec.get("note") and single:
            note = self._info_beside(menu_row, raw, spec["note"], pack=False)
            flow.append(note)
            note.pack(side="left", padx=(0, 6))
        put(raw)      # (order in the row: control, info symbol, raw value)
        frame._relayout = lambda available: flow_layout(flow, available, menu_row)
        self._add_reflow(frame)
        if spec.get("note") and not single:
            note = InfoLabel(frame)
            note.set_info(spec["note"])
            note.pack(anchor="w", padx=4)
        return frame

    def _build_derived_widget(self, key: str, var: tk.StringVar, spec: dict):
        """Dropdown whose choice is a combination of values in several parameters (e.g. Gamma Category = a set of flags).

        option["match"]  {id: {field: value}}: the option is shown while all of these values are set
        option["set"]    {id: {field: value}}: written when the option is picked (plus set_models[model] and the "set_if" rules)
        """
        options = spec["options"]
        selects = {label: dict(sel, choices={k: with_raw(v, k) for k, v in sel["choices"].items()})
                   for label, sel in spec.get("selects", {}).items()}     # option label -> {"id", "field", "choices"}: the second dropdown follows the first
        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        row = self._marked_row(frame)
        ctk.CTkLabel(row, text=spec.get("label", ""), text_color="gray").pack(side="left", padx=(0, 6)) if spec.get("label") else None
        menu = ctk.CTkOptionMenu(row, values=[o["label"] for o in options], width=self._menu_width([o["label"] for o in options], 150), dynamic_resizing=False)
        menu.pack(side="left")
        select_menu = None
        if selects:
            ctk.CTkLabel(row, text=spec.get("select_label", "Select"), text_color="gray").pack(side="left", padx=(14, 6))
            select_menu = ctk.CTkOptionMenu(row, values=["–"], width=self._menu_width([v for sel in selects.values() for v in sel["choices"].values()], 210), dynamic_resizing=False)
            select_menu.pack(side="left")

        def holds(option) -> bool:
            return all(self._field_value(pid, int(f)) == v for pid, fields in option["match"].items() for f, v in fields.items())

        def current_label() -> str:
            return next((o["label"] for o in options if holds(o)), tr("unknown combination"))

        def pick(label):
            option = next((o for o in options if o["label"] == label), None)
            if option is None:
                return
            self._last_key = None   # every dropdown choice is its own undo step
            values = {pid: dict(fields) for pid, fields in option["set"].items()}
            for pid, fields in option.get("set_models", {}).get(self.scene.model, {}).items():
                values.setdefault(pid, {}).update(fields)
            for rule in option.get("set_if", []):
                if self._cond_holds(rule["cond"]):
                    for pid, fields in rule["set"].items():
                        values.setdefault(pid, {}).update(fields)
            keep = spec.get("remember")     # settings that only exist in one option (Knee, Black Gamma in STD): off outside, the old state comes back in it
            if keep:
                old_label = current_label()
                if old_label == keep["option"] and label != old_label:
                    self._stash[(key, old_label)] = {pid: self._field_value(pid, 0) for pid in keep["ids"] if pid in self.vars}
                    for pid in keep["ids"]:
                        values.setdefault(pid, {})["0"] = "0"
                elif label == keep["option"] and old_label != label:
                    for pid, value in self._stash.get((key, label), {}).items():
                        if value is not None:
                            values.setdefault(pid, {})["0"] = value
            self._apply_companions(key, values)
            refresh()

        def refresh_select(label):
            if select_menu is None:
                return
            sel = selects.get(label)
            if sel is None:        # categories without sub-options (S-Log2, S-Log3): select = category
                select_menu.configure(values=["–"], state="disabled")
                select_menu.set("–" if label in {o["label"] for o in options} else "")
                return
            now = self._field_value(sel["id"], int(sel.get("field", 0)))
            labels = list(sel["choices"].values()) + ([] if now in sel["choices"] else [tr("{value} (unknown)").format(value=now)])
            select_menu.configure(values=labels, state="normal")
            select_menu.set(sel["choices"].get(now, tr("{value} (unknown)").format(value=now)))

        def pick_select(label):
            sel = selects.get(current_label())
            if sel is None:
                return
            value = next((k for k, v in sel["choices"].items() if v == label), None)
            if value is None:
                return
            self._last_key = None   # every dropdown choice is its own undo step
            self._apply_companions(key, {sel["id"]: {str(sel.get("field", 0)): value}})
            refresh()

        def refresh():
            label = current_label()
            labels = [o["label"] for o in options] + ([] if any(o["label"] == label for o in options) else [label])
            disabled = {o["label"]: reason for o in options for ok, reason in [self._option_state(o.get("requires"))] if not ok}
            self._fill_menu(menu, labels, disabled)
            menu.set(label)
            refresh_select(label)

        menu.configure(command=pick)
        if select_menu is not None:
            select_menu.configure(command=pick_select)
        frame._refresh = refresh
        frame._availability = refresh
        frame._derived_deps = ({pid for o in options for pid in o["match"]} | {x["id"] for x in selects.values()}) - {key}
        raw = ctk.CTkLabel(row, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray")
        raw.pack(side="left", padx=8)
        self._info_beside(row, raw, spec.get("note"))
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        return frame

    def _build_axis_widget(self, var: tk.StringVar, spec: dict):
        """Multi Matrix: choose an axis, then edit its hue and saturation (like the camera menu). Axes with a value are marked."""
        axes, hue0, sat0, unit = spec["axes"], spec["hue_start"], spec["sat_start"], spec["unit"]
        lo, hi = spec["range"]
        max_raw, min_raw = spec.get("max_raw"), spec.get("min_raw")
        parts = var.get().split(",")
        if len(parts) < max(hue0, sat0) + len(axes):
            return None
        try:
            [int(x) for x in parts]
        except ValueError:
            return None
        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        row = self._marked_row(frame)
        current_axis = tk.IntVar(value=0)

        def raw_of(start):
            return int(var.get().split(",")[start + current_axis.get()])

        def shown(start) -> int:
            return max(lo, min(hi, round(raw_of(start) / unit)))

        def write(start, new):
            new = max(lo, min(hi, new))
            if new != shown(start):
                raw = round(new * unit)
                if max_raw and abs(new) == hi:
                    raw = max_raw if new > 0 else min_raw
                items = var.get().split(",")
                items[start + current_axis.get()] = str(raw)
                var.set(",".join(items))

        def label_of(i):
            changed = int(var.get().split(",")[hue0 + i]) != 0 or int(var.get().split(",")[sat0 + i]) != 0
            return ("● " if changed else "   ") + axes[i]

        axis_cell = ctk.CTkFrame(row, fg_color="transparent")      # label above the dropdown like above the hue and saturation fields
        axis_cell.pack(side="left", padx=(0, 10))
        ctk.CTkLabel(axis_cell, text="Axis", text_color="gray").pack()
        menu = ctk.CTkOptionMenu(axis_cell, values=[label_of(i) for i in range(len(axes))], width=120, dynamic_resizing=False)
        menu.pack()
        controls = {}
        for start, name in ((hue0, "Hue"), (sat0, "Saturation")):
            cell = ctk.CTkFrame(row, fg_color="transparent")
            cell.pack(side="left", padx=4)
            ctk.CTkLabel(cell, text=name, text_color="gray").pack()
            line = ctk.CTkFrame(cell, fg_color="transparent")
            line.pack()
            entry = ctk.CTkEntry(line, width=52, justify="center")

            def bump(delta, start=start):
                self._last_key = None   # every click is its own undo step
                write(start, shown(start) + delta)
                refresh()

            def commit(_e=None, start=start, entry=entry):
                try:
                    write(start, int(entry.get().strip()))
                except ValueError:
                    pass
                refresh()

            for text, delta in (("−10", -10), ("−1", -1)):
                ctk.CTkButton(line, text=text, width=38, height=26, command=lambda d=delta, b=bump: b(d)).pack(side="left", padx=(0, 2))
            entry.pack(side="left", padx=2)
            for text, delta in (("+1", 1), ("+10", 10)):
                ctk.CTkButton(line, text=text, width=38, height=26, command=lambda d=delta, b=bump: b(d)).pack(side="left", padx=(2, 0))
            entry.bind("<Return>", commit)
            entry.bind("<FocusOut>", commit)
            entry.commit = commit       # the tests commit directly (a synthetic focus event is not reliably delivered)
            controls[start] = entry

        def refresh():
            labels = [label_of(i) for i in range(len(axes))]
            menu.configure(values=labels)
            menu.set(labels[current_axis.get()])
            for start, entry in controls.items():
                entry.delete(0, "end")
                entry.insert(0, str(shown(start)))

        def pick(label):
            current_axis.set(next(i for i in range(len(axes)) if label.endswith(axes[i]) and label.strip(" ●") == axes[i]))
            refresh()

        menu.configure(command=pick)
        frame._refresh = refresh
        frame._controls = controls
        raw = ctk.CTkLabel(frame, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray", wraplength=430, justify="left")
        raw.pack(anchor="w", padx=4)
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        if spec.get("note"):
            note = InfoLabel(frame)
            note.set_info(spec["note"])
            note.pack(anchor="w", padx=4)
        refresh()
        return frame

    def _build_checkbox_widget(self, var: tk.StringVar, spec: dict):
        """Check box for an on/off field of a value (the other fields stay untouched)."""
        idx, on, off = spec.get("index", 0), spec.get("on", "1"), spec.get("off", "0")
        parts = var.get().split(",")
        if idx >= len(parts) or parts[idx].strip() not in (on, off):
            return None
        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        row = self._marked_row(frame)
        state = tk.BooleanVar(value=parts[idx].strip() == on)

        def toggled():
            self._last_key = None   # every click is its own undo step
            items = var.get().split(",")
            items[idx] = on if state.get() else off
            var.set(",".join(items))

        box = ctk.CTkCheckBox(row, text=spec.get("text", "an"), variable=state, command=toggled, width=20, checkbox_width=22, checkbox_height=22)
        box.pack(side="left")

        def refresh():
            state.set(var.get().split(",")[idx].strip() == on)

        frame._refresh = refresh
        raw = ctk.CTkLabel(row, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray")
        raw.pack(side="left", padx=12)
        self._info_beside(row, raw, spec.get("note"))
        var.trace_add("write", lambda *_a: (raw.configure(text=tr("Raw value: {value}").format(value=var.get())), refresh()))
        return frame

    def _info_beside(self, row, before, text, pack: bool = True):
        """Info symbol with its text as a tooltip inside the control row (in front of `before`); None when there is no text."""
        if not text:
            return None
        note = InfoLabel(row)
        note.set_info(text)
        if pack:
            note.pack(side="left", padx=(8, 0), before=before)
        return note

    def _marked_row(self, frame) -> ctk.CTkFrame:
        """Row for the controls of a parameter inside `frame`; its surrounding border turns yellow when the value is changed.

        The border is always 2 px wide (only its colour changes) and the controls are padded so they do not cover it.
        """
        mark = ctk.CTkFrame(frame, fg_color="transparent", border_width=2, border_color=self._c["card"], corner_radius=4)
        mark.pack(anchor="w")
        frame._mark = mark
        row = ctk.CTkFrame(mark, fg_color="transparent")
        row.pack(padx=4, pady=4)
        return row

    def _build_hexbytes_widget(self, var: tk.StringVar, spec: dict):
        """Entry for a value that holds bytes (Users Bit: eight hex digits, shown and typed as hex, stored as decimal bytes)."""
        count = spec.get("count", 4)
        try:
            hexbytes_text(var.get(), count)
        except ValueError:
            return None
        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        row = self._marked_row(frame)
        entry = ctk.CTkEntry(row, width=self._sc(130), justify="center")
        entry.pack(side="left", padx=4)

        def show():
            try:
                text = hexbytes_text(var.get(), count)
            except ValueError:
                return
            entry.delete(0, "end")
            entry.insert(0, text)

        def commit(_event=None):
            new = hexbytes_raw(entry.get(), count, var.get())
            if new is not None and new != var.get():
                var.set(new)
            show()

        entry.bind("<Return>", commit)
        entry.bind("<FocusOut>", commit)
        entry.commit = commit
        show()
        frame._refresh = show
        raw = ctk.CTkLabel(row, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray")
        raw.pack(side="left", padx=(12, 0))
        self._info_beside(row, raw, spec.get("note"))
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        return frame

    def _build_counter_widget(self, var: tk.StringVar, spec: dict):
        """Number entry with -10/-1/+1/+10 buttons for one field of a value (the other fields stay untouched)."""
        idx, lo, hi, unit = spec["index"], spec["min"], spec["max"], spec.get("unit", "")
        scale, decimals = spec.get("scale"), spec.get("decimals", 2)   # optional display scale (raw 45 shown as 0.45)
        small, large, snap = spec.get("small", 1), spec.get("large", 10), spec.get("snap")   # button steps and grid of allowed values
        parts = var.get().split(",")
        if idx >= len(parts):
            return None
        try:
            int(parts[idx])
        except ValueError:
            return None
        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        row = self._marked_row(frame)

        def current() -> int:
            return int(var.get().split(",")[idx])

        def set_number(new: int):
            if snap:
                new = lo + round((new - lo) / snap) * snap
            new = max(lo, min(hi, new))
            if new != current():
                items = var.get().split(",")
                items[idx] = str(new)
                var.set(",".join(items))

        entry = ctk.CTkEntry(row, width=64, justify="center")

        def show():
            entry.delete(0, "end")
            entry.insert(0, f"{current() * scale:.{decimals}f}" if scale else str(current()))

        def commit(_event=None):
            try:
                text = entry.get().strip().replace(",", ".")
                set_number(round(float(text) / scale) if scale else int(text))
            except ValueError:
                pass
            show()

        def bump(delta: int):
            self._last_key = None   # every click is its own undo step
            set_number(current() + delta)
            show()

        def button(text, delta):
            ctk.CTkButton(row, text=text, width=(54 if scale else 40), height=26, command=lambda: bump(delta)).pack(side="left", padx=(0, 2))

        def caption(step: int) -> str:
            return f"{step * scale:.{decimals}f}".replace(".", ",") if scale else str(step)

        button(f"−{caption(large)}", -large)
        button(f"−{caption(small)}", -small)
        entry.pack(side="left", padx=4)
        button(f"+{caption(small)}", small)
        button(f"+{caption(large)}", large)
        if unit:
            ctk.CTkLabel(row, text=unit, text_color="gray").pack(side="left", padx=(4, 0))
        entry.bind("<Return>", commit)
        entry.bind("<FocusOut>", commit)
        entry.commit = commit       # the tests commit directly (a synthetic focus event is not reliably delivered)
        show()
        frame._refresh = show
        raw = ctk.CTkLabel(row, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray")
        raw.pack(side="left", padx=(12, 0))
        self._info_beside(row, raw, spec.get("note"))
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        return frame

    def _build_step_widget(self, var: tk.StringVar, spec: dict):
        """Menu-step editor (-99..+99) for scaled raw values; unchanged fields keep their exact raw value."""
        fields, unit = spec["fields"], spec["unit"]
        lo, hi = spec["range"]
        max_raw = spec.get("max_raw")
        min_raw = spec.get("min_raw", -max_raw if max_raw else None)   # the limit step can be stored asymmetrically (B Gamma -99 = -32768)
        parts = var.get().split(",")
        if len(parts) <= max(f["index"] for f in fields):
            return None
        try:
            for f in fields:
                if "choices" not in f and "choices_from" not in f:
                    int(parts[f["index"]])
        except ValueError:
            return None

        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        body = frame
        if spec.get("sub_elements"):      # the cells are laid out in a grid of their own: the (wide) line of sub-element check boxes below must not stretch it
            body = ctk.CTkFrame(frame, fg_color="transparent")
            body.pack(anchor="w")
        per_row = 3 if spec.get("compact") else 2
        refreshers: list = []
        frame._refresh = lambda: [r() for r in refreshers]

        def set_item(idx, text):
            items = var.get().split(",")
            lead = items[idx][: len(items[idx]) - len(items[idx].lstrip())]
            items[idx] = lead + text
            var.set(",".join(items))

        def make_choice(cell, f):
            if f.get("choices_from") == "user_menu":      # the menu items of the user menu: the known names, and the numbers of this file that have no name yet
                choices = user_menu_choices((self.scene.params.get(f"{slot:05d}", "") for slot in range(1, 21)), self.scene.model)
                f = dict(f, choices=choices)
            idx, choices = f["index"], {k: with_raw(v, k) for k, v in f["choices"].items()} if "choices_from" not in f else f["choices"]
            cur = var.get().split(",")[idx].strip()
            labels = list(choices.values())
            if cur not in choices:
                labels.append(tr("{value} (unknown)").format(value=cur))
            pair = onoff_labels(f["choices"])
            if pair:
                menu = OnOffBox(cell, choices[pair[0]], choices[pair[1]])
            else:
                menu = ctk.CTkOptionMenu(cell, values=labels, width=self._menu_width(labels, 100), dynamic_resizing=False)
            menu.set(choices.get(cur, tr("{value} (unknown)").format(value=cur)))
            is_slot = f.get("choices_from") == "user_menu"
            my_key = lambda: next((k for k, v in self.vars.items() if v is var), None)      # (the variable is in self.vars only after the row is built)

            def in_other_slots() -> dict:
                """Code of an item -> number of the slot it is in, for the other slots: a menu item can be in the user menu only once."""
                used, mine_key = {}, my_key()
                for number in range(1, USER_SLOTS + 1):
                    key = f"{number:05d}"
                    if key != mine_key and key in self.vars:
                        code = self.vars[key].get().split(",")[0].strip()
                        if code not in ("0", ""):
                            used.setdefault(code, number)
                return used

            def choose(lab):
                self._last_key = None   # every dropdown choice is its own undo step
                if f.get("choices_from") == "user_menu":      # the sub-element flags of the file follow the item: one undo step for both
                    code = next((k for k, v in choices.items() if v == lab), None)
                    mine = next((k for k, v in self.vars.items() if v is var), None)
                    taken = in_other_slots().get(code)
                    if taken is not None:      # (the list greys such items out; this guards the other ways in)
                        self.lbl_switch.configure(text=tr("{name} is already in slot {number}: a menu item can be in the user menu once only.").format(name=lab, number=taken))
                        refresh_choice()
                        return
                    if code is not None and mine is not None:
                        old = var.get().split(",")[idx].strip()
                        parts = var.get().split(",")
                        parts[idx] = code
                        if len(parts) > 1 and code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE:      # the second value follows the item (not shown: nobody sets it by hand)
                            parts[1] = user_menu_slot_sub(int(code) - USER_MENU_BASE) or parts[1]
                        values = {mine: ",".join(parts), **self._user_flag_changes(mine, old, code)}
                        values.update(self._packed_slots(values))      # the camera has no gaps: an emptied slot closes up, an item put behind the last one moves up
                        self._set_values("__user_item__", values)
                    return
                next((set_item(idx, k) for k, v in choices.items() if v == lab), None)

            def on_box(label=None):
                if label is not None:
                    menu.set(label)
                choose(menu.label())

            menu.configure(command=on_box if pair else choose)
            menu.pack()

            def refresh_choice():
                now = var.get().split(",")[idx].strip()
                labels_now = list(choices.values()) + ([] if now in choices else [tr("{value} (unknown)").format(value=now)])
                menu.configure(values=labels_now)
                menu.set(choices.get(now, tr("{value} (unknown)").format(value=now)))
                if is_slot and not pair and my_key() is not None:      # the items that are in other slots stay visible but cannot be picked
                    used = in_other_slots()
                    self._fill_menu(menu, labels_now, {label: tr("already in slot {number}").format(number=used[code]) for code, label in choices.items() if code in used})
                    self._user_slot_updaters[my_key()] = refresh_choice

            refreshers.append(refresh_choice)
            if is_slot:      # once the row is in the table (its variable is known then): grey out what sits in another slot
                def first_refresh():
                    try:
                        refresh_choice()
                    except tk.TclError:
                        pass
                menu.after_idle(first_refresh)

        def make_step(cell, f):
            idx = f["index"]
            own_range = "range" in f      # fields can have their own unit, range and sign (e.g. hue 0..359 degrees)
            flo, fhi = f["range"] if own_range else (lo, hi)
            funit, fsign = f.get("unit", unit), f.get("sign", 1)
            small, snap = f.get("small", 1), f.get("snap")      # the small buttons (default 1 step) and a grid the value snaps to (Preset White: 100 K)
            shown = lambda: str(max(flo, min(fhi, raw_to_step(int(var.get().split(",")[idx]), funit, fsign, f.get("trunc", False)))))
            row = ctk.CTkFrame(cell, fg_color="transparent")
            row.pack()
            entry = ctk.CTkEntry(row, width=f.get("entry_width", 52), justify="center")
            entry.insert(0, shown())
            swatch = None
            sat_idx = f.get("sat_index")      # hue and saturation together make one colour field
            def swatch_color():
                if sat_idx is None:
                    return hue_hex(int(shown()))
                return hue_sat_hex(int(shown()), raw_to_step(int(var.get().split(",")[sat_idx]), unit, 1, False))
            if f.get("swatch") == "hue":
                swatch = ctk.CTkFrame(row, width=26, height=26, corner_radius=4, fg_color=swatch_color())

            def apply(new: int):
                if snap:
                    new = round(new / snap) * snap
                new = max(flo, min(fhi, new))
                if new != int(shown()):
                    raw = round(fsign * new * funit)
                    if max_raw and not own_range and abs(new) == hi:
                        raw = max_raw if new > 0 else min_raw  # camera stores the limit steps as +-32767 (or the spec's min_raw)
                    set_item(idx, str(raw))
                show_all()

            def show_all():
                entry.delete(0, "end")
                entry.insert(0, shown())
                if swatch is not None:
                    swatch.configure(fg_color=swatch_color())
                if hint_label is not None:
                    clicks = int(shown())
                    menu_step = (abs(clicks) // hint["per"]) * (1 if clicks >= 0 else -1)
                    hint_label.configure(text=tr("Camera menu shows: {value}").format(value=f"{menu_step:+d}" if menu_step else "0"))

            def pick_colour(hue: int, saturation: int):
                """The colour wheel gave hue and saturation: both fields change as one undo step."""
                self._last_key = None
                for index, value, fsgn, fu in ((idx, hue, fsign, funit), (sat_idx, saturation, 1, unit)):
                    raw_value = round(fsgn * value * fu)
                    if index == sat_idx and max_raw and abs(value) == hi:
                        raw_value = max_raw if value > 0 else min_raw
                    set_item(index, str(raw_value))
                for refresh in refreshers:
                    refresh()

            def open_wheel(invisible: bool = False):
                current = raw_to_step(int(var.get().split(",")[sat_idx]), unit, 1, False)
                w_idx = f.get("width_index")
                width = raw_to_step(int(var.get().split(",")[w_idx]), fields[w_idx].get("unit", unit), 1, False) if w_idx is not None else None
                old = getattr(self, "_wheel", None)
                if old is not None and old.winfo_exists():
                    old.destroy()      # one wheel at a time
                wheel = ColorWheelDialog(self, int(shown()), current, pick_colour, invisible=invisible, width=width)
                self._wheel = wheel
                return wheel

            if sat_idx is not None:
                frame._open_wheel = open_wheel
            def commit(_event=None):
                try:
                    apply(int(entry.get().strip()))
                except ValueError:
                    apply(int(shown()))

            def bump(delta: int):
                self._last_key = None   # every click is its own undo step
                apply(int(shown()) + delta)

            def button(text, delta):
                return ctk.CTkButton(row, text=text, width=38, height=26, command=lambda: bump(delta))

            big = f.get("big", 10)      # the large buttons: Master Black moves a whole menu step (8 wheel clicks)
            button(f"−{big}", -big).pack(side="left", padx=(0, 2))
            button(f"−{small}", -small).pack(side="left", padx=(0, 2))
            entry.pack(side="left", padx=2)
            button(f"+{small}", small).pack(side="left", padx=(2, 0))
            button(f"+{big}", big).pack(side="left", padx=(2, 0))
            hint = f.get("hint")      # what the camera menu shows for this fine value (Master Black: 8 wheel clicks = one menu step, cut towards zero)
            hint_label = None
            if hint and self.scene.model in hint.get("models", [self.scene.model]):
                hint_label = ctk.CTkLabel(row, text="", text_color="gray")
                hint_label.pack(side="left", padx=(14, 0))
                explain = InfoLabel(row)
                explain.set_info(tr("The small buttons move the wheel by one click, the large buttons by a whole menu step ({n} clicks). The camera menu shows the number of clicks divided by {n}, cut towards zero: around zero {zero} clicks all show 0.").format(n=hint["per"], zero=2 * hint["per"] - 1))
                explain.pack(side="left", padx=(6, 0))
            if swatch is not None:
                swatch.pack(side="left", padx=(8, 0))
                if sat_idx is not None:
                    swatch.configure(cursor="hand2")
                    swatch.bind("<Button-1>", lambda _e: open_wheel())
                    var.trace_add("write", lambda *_a: swatch.winfo_exists() and swatch.configure(fg_color=swatch_color()))
            entry.bind("<Return>", commit)
            entry.bind("<FocusOut>", commit)
            entry.commit = commit       # the tests commit directly (a synthetic focus event is not reliably delivered)

            show_all()
            refreshers.append(show_all)

        cells = []
        for n, f in enumerate([f for f in fields if not f.get("hidden")]):      # (a hidden field keeps its value in the file and is not shown)
            cell = ctk.CTkFrame(body, fg_color="transparent")
            cell.grid(row=n // per_row, column=n % per_row, padx=4, pady=2)
            ctk.CTkLabel(cell, text=f["label"], text_color="gray").pack()
            (make_choice if "choices" in f or "choices_from" in f else make_step)(cell, f)
            cells.append(cell)
        swap = spec.get("swap")      # user menu slots: move the entry one slot up / down (swaps the values with the neighbour)
        if swap:
            def move(other_id):
                other = self.vars.get(other_id)
                mine = next((k for k, v in self.vars.items() if v is var), None)
                if other is None or mine is None:
                    return
                self._last_key = None
                values = {mine: other.get(), other_id: var.get()}
                values.update(self._packed_slots(values))      # moving an item into an empty slot would leave a gap: the order stays packed
                self._set_values("__swap__", values)
                self._last_key = None

            cell = ctk.CTkFrame(body, fg_color="transparent")
            cell.grid(row=(len(fields)) // per_row, column=len(fields) % per_row, padx=4, pady=2)
            ctk.CTkLabel(cell, text=tr("Move"), text_color="gray").pack()
            bar = ctk.CTkFrame(cell, fg_color="transparent")
            bar.pack()
            for symbol, other_id in (("▲", swap.get("up")), ("▼", swap.get("down"))):
                ctk.CTkButton(bar, text=symbol, width=30, height=26, state="normal" if other_id else "disabled",
                              command=(lambda o=other_id: move(o))).pack(side="left", padx=2)
            cells.append(cell)
        raw = ctk.CTkLabel(body, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray", wraplength=430, justify="left")
        raw.grid(row=(len(fields) - 1) // per_row + 1, column=0, columnspan=per_row, sticky="w", padx=4)
        var.trace_add("write", lambda *_a: raw.configure(text=tr("Raw value: {value}").format(value=var.get())))
        help_label = None
        if spec.get("sub_elements") == "user_menu":      # what the chosen menu item is, under its raw value
            help_label = ctk.CTkLabel(body, text="", text_color="gray", wraplength=430, justify="left")
            help_label.grid(row=(len(fields) - 1) // per_row + 2, column=0, columnspan=per_row, sticky="w", padx=4)

            def show_item_help(*_a):
                code = var.get().split(",")[0].strip()
                number = int(code) - USER_MENU_BASE if code.lstrip("-").isdigit() and int(code) > USER_MENU_BASE else None
                if help_label.winfo_exists():
                    help_label.configure(text=load_user_menu_help().get(number, "") if number is not None else "")

            var.trace_add("write", show_item_help)
            show_item_help()
        subs = ctk.CTkFrame(frame, fg_color="transparent") if spec.get("sub_elements") == "user_menu" else None      # check boxes for the sub-elements of the item of a user menu slot
        watched: set = set()
        room = [0.0]      # width the line of check boxes may use (set by relayout), the line is as wide as the window allows and wraps there
        lines: list = []

        built: dict = {}      # what the check boxes show now: the item and the variables of the boxes (the boxes are kept while only flags change)

        def show_subs(*_a):
            """One check box per sub-element of the chosen item (where the item and its flags are known); each is a flag of the file."""
            if subs is None:
                return
            code = var.get().split(",")[0].strip()
            number = int(code) - USER_MENU_BASE if code.lstrip("-").isdigit() and int(code) >= USER_MENU_BASE else None
            known = load_user_menu_subs().get(number) if number is not None else None
            if known:      # a model can have fewer sub-elements (the FS7 has no Auto ND Filter, six assignable buttons): only the flags the file holds are shown
                present = [(name, fid) for name, fid in zip(*known) if fid in self.vars]
                known = ([n for n, _f in present], [f for _n, f in present])
            if not known or not known[1]:
                for w in subs.winfo_children():
                    w.destroy()
                built.clear()
                subs.pack_forget()
                return
            if built.get("number") == number and built.get("lines") and built["lines"][0].winfo_exists():
                # the same item: only the flags changed. The boxes stay where they are and take the new states (rebuilding them showed the boxes
                # piled up for a moment before they moved to their places)
                for state, fid in zip(built["states"], known[1]):
                    state.set(self.vars[fid].get().strip() == "1")
                all_on_now = all(self.vars[fid].get().strip() == "1" for fid in known[1])
                built["all_state"].set(all_on_now)
                built["all_box"].configure(state="disabled" if all_on_now else "normal")
                return
            for w in subs.winfo_children():
                w.destroy()
            subs.pack(anchor="w", fill="x", padx=4, pady=(0, 2))
            ctk.CTkLabel(subs, text=tr("Sub-elements"), text_color="gray").pack(anchor="w")      # the caption has a line of its own: the check boxes below start at the left edge
            line = ctk.CTkFrame(subs, fg_color="transparent", width=max(200, room[0]) if room[0] else 700)
            line.pack(fill="x")
            lines[:] = [line]
            items = []
            slot_key = next((k for k, v in self.vars.items() if v is var), None)

            def apply_flags(changes: dict):
                """Write the flags of the check boxes as one undo step. An item without any sub-element is not kept by the camera: it leaves the menu (the slots behind move up)."""
                self._last_key = None
                values = dict(changes)
                on_now = [fid for fid in known[1] if values.get(fid, self.vars[fid].get()).strip() == "1"]
                if not on_now and slot_key is not None:
                    values[slot_key] = "0,0"
                    values.update(self._packed_slots(values))
                    self.lbl_switch.configure(text=tr("{name} has no sub-element left: the camera does not keep such an item, so it was taken out of the menu.").format(
                        name=load_user_menu_names().get(str(number), "")))
                self._set_values("__user_sub__", values)
                self._last_key = None

            all_on = all(self.vars[fid].get().strip() == "1" for fid in known[1])
            all_state = tk.BooleanVar(value=all_on)
            # "All" only switches everything on (it is not a way to empty the item by accident): it is greyed out and ticked while everything is on already.
            # It looks different from the sub-elements (own colour, bold) and a bar separates it from them.
            all_box = ctk.CTkCheckBox(line, text=tr("All"), variable=all_state, width=20, state="disabled" if all_on else "normal", font=ctk.CTkFont(weight="bold"),
                                      fg_color="#3a8f5c", hover_color="#2f7a4d", border_color="#3a8f5c", command=lambda: apply_flags({fid: "1" for fid in known[1]}))
            items.append(all_box)
            items.append(ctk.CTkLabel(line, text="│", text_color="gray"))
            states = []
            for name, fid in zip(*known):
                state = tk.BooleanVar(value=self.vars[fid].get().strip() == "1")
                states.append(state)
                items.append(ctk.CTkCheckBox(line, text=name, variable=state, command=lambda fid=fid, state=state: apply_flags({fid: "1" if state.get() else "0"}), width=20))
                if fid not in watched:
                    watched.add(fid)
                    self.vars[fid].trace_add("write", lambda *_a: self.after_idle(show_subs) if subs.winfo_exists() else None)
            built.update(number=number, lines=lines, states=states, all_state=all_state, all_box=all_box)
            flow = FlowRow(line, items)      # wraps in a narrow window
            subs.update_idletasks()      # the width is known now: the boxes go to their places at once, not in a second step
            flow.layout(force=True)

        if subs is not None:
            var.trace_add("write", lambda *_a: self.after_idle(show_subs) if subs.winfo_exists() else None)
            frame._refresh = lambda: [r() for r in refreshers] + [show_subs()]
            self.after_idle(show_subs)

        def relayout(available: int):
            """Put as many cells in a line as fit into the available width (physical pixels): fields wrap only when the window is narrow."""
            width = max(c.winfo_reqwidth() for c in cells) + 8
            per = max(1, min(len(cells), available // width))
            if spec.get("compact"):      # cells of different widths (user menu slot): the most columns whose widest cells fit
                widths = [c.winfo_reqwidth() + 8 for c in cells]
                per = next((count for count in range(len(cells), 1, -1) if sum(max(widths[i::count]) for i in range(count)) <= available), 1)
            room[0] = available / frame._get_widget_scaling() - 16
            if lines and lines[0].winfo_exists() and abs(lines[0].cget("width") - room[0]) > 2 and room[0] > 200:
                lines[0].configure(width=room[0])
            for n, cell in enumerate(cells):
                cell.grid(row=n // per, column=n % per, padx=4, pady=2)
            raw.grid(row=(len(cells) - 1) // per + 1, column=0, columnspan=per, sticky="w", padx=4)
            if help_label is not None:
                help_label.grid(row=(len(cells) - 1) // per + 2, column=0, columnspan=per, sticky="w", padx=4)

        frame._relayout = relayout
        self._add_reflow(frame)
        return frame

    # -- undo / redo ------------------------------------------------------- #
    def _snapshot(self) -> dict:
        self._collect()
        s = self.scene
        if self.session:
            store = {m: dict(p) for m, p in self.session.store.items()}
            baseline = {m: dict(p) for m, p in self.session.baseline.items()}
        else:
            store, baseline = {f"{self.kind}:{s.model}": dict(s.params)}, None
        stash = {k: dict(v) for k, v in self._stash.items()}
        return {"name": s.name, "model": s.model, "kind": self.kind, "number": s.number, "store": store, "baseline": baseline, "stash": stash}

    def _can_refresh_in_place(self) -> bool:
        """True if the table already shows the same parameters of the same type and model: then only the values change."""
        return (bool(self.vars) and set(self.vars) == set(self.scene.params) and self._built_model == self.scene.model
                and self._built_kind == self.kind and self._built_db == self.param_db and self._built_look == self._look()
                and self._built_choices == self._user_choice_keys())

    @lazy
    def _refresh_in_place(self, reset_original: bool = False):
        """Update the widgets to the values of self.scene (a full rebuild takes seconds for ALL files)."""
        s = self.scene
        if reset_original:
            self.original = dict(s.params)
        self._busy = True
        self.var_name.set(s.name)
        self.var_number.set(s.number)
        changed = []
        self._bulk = True
        try:
            for key, var in self.vars.items():
                if var.get() != s.params[key]:
                    var.set(s.params[key])
                    changed.append(key)
        finally:
            self._bulk = False
        for key in self.vars:
            self._paint_mark(key)
        self._unlock_rows(set(changed))      # a greyed-out entry ignores new text: unlock the rows that change first, lock again afterwards
        for key in changed:
            refresh = getattr(self.entries.get(key), "_refresh", None)
            if refresh:
                refresh()
        self._refresh_availability()      # and lock again what the new values lock
        self._busy = False
        self._refresh_vf_preview()

    def _restore(self, snap: dict):
        s = self.scene
        s.name, s.model, s.number = snap["name"], snap["model"], snap["number"]
        self._stash = {k: dict(v) for k, v in snap["stash"].items()}
        if snap["kind"] != self.kind:
            self._apply_kind(snap["kind"])
        if self.session:
            self.session.store = {m: dict(p) for m, p in snap["store"].items()}
            self.session.baseline = {m: dict(p) for m, p in snap["baseline"].items()}
            self.session.model = s.model
            self.session.kind = self.kind
            s.params = self.session.store[self.session.key]
        else:
            s.params = dict(snap["store"][f"{self.kind}:{s.model}"])
        if self._can_refresh_in_place():
            self._refresh_in_place()
            self._update_history_buttons()
        else:
            self._populate(reset_original=False)
            for key in self.vars:
                self._paint_mark(key)

    def _state_key(self) -> tuple:
        snap = self._snapshot()
        # only what would be saved: the profile that is currently shown (the other profile is kept in the session)
        return (snap["name"], snap["model"], snap["kind"], snap["number"], snap["store"][f"{snap['kind']}:{snap['model']}"])

    def _is_dirty(self) -> bool:
        return bool(self.scene) and self._saved is not None and self._state_key() != self._saved

    def _confirm_discard(self, action: str) -> bool:
        """True if the action may go on: no unsaved changes, or they were saved / may be dropped."""
        if not self._is_dirty():
            return True
        answer = messagebox.askyesnocancel(
            APP_NAME, tr("{file} has unsaved changes.\n\nSave before {action}?").format(file=self._file_label() or tr("The file"), action=action)
        )
        if answer is None:
            return False
        if answer:
            self.save()
            return not self._is_dirty()   # saving was cancelled or failed: do not go on
        return True

    def on_close(self):
        """Ask whether to save unsaved changes before the window closes."""
        if self._confirm_discard("Exit"):
            state = self._window_settings()
            if state:
                save_settings(window=state)
            save_settings(tab=self._tab)
            self.destroy()

    def _default_window_size(self) -> tuple[int, int]:
        """Size of a new window in unscaled units (the Multi Matrix row, axis / hue / saturation, needs about 1050)."""
        scale = ctk.ScalingTracker.get_window_scaling(self)
        screen_w, screen_h = self.winfo_screenwidth() / scale, self.winfo_screenheight() / scale
        return int(min(1150, screen_w * 0.9)), int(min(700, screen_h * 0.85))

    def reset_window(self):
        """View > Reset window size and position: normal state, default size, centred on the screen."""
        self.state("normal")
        width, height = self._default_window_size()
        scale = ctk.ScalingTracker.get_window_scaling(self)
        x = max(0, (self.winfo_screenwidth() - round(width * scale)) // 2)
        y = max(0, (self.winfo_screenheight() - round(height * scale)) // 3)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.update_idletasks()
        self._remember_window()

    def _raw_geometry(self) -> str:
        """Geometry string in screen pixels (customtkinter's geometry() returns unscaled sizes)."""
        return tk.Tk.wm_geometry(self)

    def _remember_window(self, event=None):
        if event is not None and event.widget is not self:
            return
        try:
            if self.state() == "normal":
                state = window_settings(self._raw_geometry(), False, ctk.ScalingTracker.get_window_scaling(self))
                if state:
                    self._window_normal = {k: state[k] for k in ("width", "height", "x", "y")}
        except tk.TclError:
            pass

    def _window_settings(self) -> dict | None:
        try:
            zoomed = self.state() == "zoomed"
            return window_settings(self._raw_geometry(), zoomed, ctk.ScalingTracker.get_window_scaling(self), self._window_normal)
        except tk.TclError:
            return None

    def _update_title(self):
        s = self.scene
        if not s or not self._file_label():
            self.title(f"{APP_NAME} v{_version}")
            return
        dirty = self._saved is not None and self._state_key() != self._saved
        self.title(f"{APP_NAME} v{_version} - {self._file_label()}{'*' if dirty else ''}")

    def _history_reset(self):
        self._saved = self._state_key()
        self._hist = [self._snapshot()]
        self._hpos = 0
        self._last_key = None
        self._update_history_buttons()

    def _record(self, key: str, force_new: bool = False, merge: bool = False) -> bool:
        """Put the current state into the history. True if it differs from the last step (then buttons, title and warnings are up to date, too)."""
        if self._busy or not self.scene or not self._hist:
            return False
        snap = self._snapshot()
        if snap == self._hist[self._hpos]:
            return False
        now = time.monotonic()
        if not force_new and key == self._last_key and (merge or now - self._last_t < COALESCE_SECONDS):
            self._hist[self._hpos] = snap
        else:
            del self._hist[self._hpos + 1 :]
            self._hist.append(snap)
            if len(self._hist) > HISTORY_LIMIT:
                del self._hist[0]
            self._hpos = len(self._hist) - 1
        self._last_key, self._last_t = key, now
        self._update_history_buttons()
        return True

    # nominal frame rates of the other television system (the 24p family exists in both and stays)
    AREA_NOMINAL = {True: {25: 30, 50: 60, 100: 120}, False: {30: 25, 60: 50, 120: 100}}

    def _switch_area_format(self, key: str, area: dict, new: str):
        """NTSC / PAL Area was switched: the recording format moves to the frame rate of the new system (50p -> 59.94p, 25p -> 29.97p, 50i -> 59.94i and the
        other way round), same codec, resolution and scan if the format list has it, else the closest rate; the companion values of the format follow. One undo step
        together with the switch; the rows are marked as changed like after any edit."""
        ntsc = new == area["ntsc"]
        fkey = area.get("format_id", "00150")
        var = self.vars.get(fkey)
        widget = (self.param_db.get(fkey) or {}).get("widget") or {}
        formats = next((x for x in widget.get("selectors", []) if x.get("filter_field")), None)
        if var is None or formats is None:
            return
        cur = [x.strip() for x in var.get().split(",")]
        field = int(formats["filter_field"])
        try:
            rate = int(cur[3]) / int(cur[2])
        except (ValueError, ZeroDivisionError, IndexError):
            return
        nominal = round(rate)
        if nominal == 24 or (cur[2] == "1001") == ntsc and cur[2] in ("1001", "1"):
            return      # the 24p family exists in both systems; a rate of the right system stays
        wanted = self.AREA_NOMINAL[ntsc].get(nominal)
        fits = lambda o: o["values"].get("2") == ("1001" if ntsc else "1") and self._option_state(o.get("requires"))[0]
        pool = [o for o in formats["options"] if o["values"].get(str(field)) == cur[field] and fits(o)]
        same = [o for o in pool if all(o["values"].get(i) == cur[int(i)] for i in "014")]        # width, height, scan
        for group in (same, pool):
            group = [o for o in group if wanted is None or round(int(o["values"]["3"]) / int(o["values"]["2"])) == wanted] or group
            if group:
                best = min(group, key=lambda o: abs(int(o["values"]["3"]) / int(o["values"]["2"]) - rate))
                break
        else:
            return
        busy = self._busy
        self._busy = True
        try:
            items = var.get().split(",")
            for i, v in best["values"].items():
                i = int(i)
                if i < len(items):
                    lead = items[i][: len(items[i]) - len(items[i].lstrip())]
                    items[i] = lead + v
            var.set(",".join(items))
            refresh = getattr(self.entries.get(fkey), "_refresh", None)
            if refresh:
                refresh()
        finally:
            self._busy = busy
        self._apply_companions(key, best.get("companions"))      # recorded under the key of the area switch: one undo step for the whole switch
        self._record(key, merge=True)
        self._update_warnings()

    def _apply_companions(self, key: str, companions: dict | None):
        """Set dependent values in other parameters (e.g. 00175, 00454) that must follow a format choice.

        Done as one history step together with the choice itself.
        """
        if not companions:
            return
        busy = self._busy
        self._busy = True
        try:
            for other, fields in companions.items():
                var = self.vars.get(other)
                if var is None:
                    continue
                items = var.get().split(",")
                for i, v in fields.items():
                    i = int(i)
                    if i < len(items):
                        lead = items[i][: len(items[i]) - len(items[i].lstrip())]
                        items[i] = lead + v
                var.set(",".join(items))
                refresh = getattr(self.entries.get(other), "_refresh", None)
                if refresh:
                    refresh()
        finally:
            self._busy = busy
        self._record(key, merge=True)  # belongs to the step of the choice, however long the choice took on a slow machine
        self._update_warnings()

    # -- options that are not possible in the current state: greyed out and not selectable ------ #
    def _field_value(self, pid: str, field: int) -> str | None:
        var = self.vars.get(pid)
        if var is None:
            return None
        parts = [x.strip() for x in var.get().split(",")]
        return parts[field] if field < len(parts) else None

    def _cond_holds(self, cond: dict) -> bool:
        """Condition on one field of a parameter: in / not_in / max / min (unknown parameters never restrict)."""
        value = self._field_value(cond["id"], cond.get("field", 0))
        if value is None:
            return True
        if "in" in cond and value not in cond["in"]:
            return False
        if "not_in" in cond and value in cond["not_in"]:
            return False
        if "max" in cond or "min" in cond:
            try:
                number = float(value)
            except ValueError:
                return True
            if "max" in cond and number > cond["max"]:
                return False
            if "min" in cond and number < cond["min"]:
                return False
        return True

    def _option_state(self, requires: list | None) -> tuple[bool, str]:
        """(available, reason). A requirement only counts when all its "when" conditions hold."""
        for req in requires or []:
            if all(self._cond_holds(g) for g in req.get("when", [])) and not self._cond_holds(req):
                return False, tr(req.get("reason", "not possible"))
        return True, ""

    @staticmethod
    def _fill_menu(menu, labels: list[str], disabled: dict[str, str]):
        """Put the labels into a dropdown; entries in `disabled` stay visible but cannot be selected (with the reason).
        A dropdown that shows exactly this already is left alone (this runs for every dropdown after every edit)."""
        dropdown = menu._dropdown_menu
        filled = getattr(menu, "_filled", None)
        if filled is not None and filled[0] is dropdown._values and filled[0] == labels and filled[1] == disabled:      # (another configure(values=...) puts another list there)
            return
        menu.configure(values=labels)
        menu._filled = (labels, dict(disabled))
        tk.Menu.configure(dropdown, disabledforeground="#8a8a8a")
        for i, label in enumerate(labels):
            if label in disabled:
                dropdown.entryconfigure(i, label=f"  {label}   –   {disabled[label]}  ", state="disabled")
            else:
                dropdown.entryconfigure(i, state="normal")

    @lazy
    def _refresh_availability(self):
        for widget in self.entries.values():
            fn = getattr(widget, "_availability", None)
            if fn:
                fn()
        self._apply_locks()
        self._update_kind_switch()

    def _scene_possible(self) -> bool:
        """SCENE files exist only in Custom mode (manual: not configurable in Cine EI)."""
        if self.kind == "user" and self.session:      # the ALL profile that is stored decides
            stored = self.session.store.get(f"all:{self.scene.model}") or {}
            return str(stored.get("00418", "0")).split(",")[0].strip() != "1"
        return not (self.kind == "all" and self._field_value("00418", 0) == "1")

    def _kinds_reachable(self) -> bool:
        """At least one other file type can be switched to."""
        return any(self.session.can_reach(k) for k in KIND_OF_EXT.values() if k != self.kind)

    def _update_lock_marks(self):
        """Mark the type switch and the model menu with a lock symbol and a tooltip reason while a choice is locked."""
        if not self.session:
            return
        kind_reason = "" if self._kinds_reachable() else tr("Switching SCENE/ALL does not exist for {model}.").format(model=self.scene.model)
        if not kind_reason and not self._scene_possible():
            kind_reason = tr("SCENE not possible: SCENE files exist in Custom mode only.")
        model_reason = "" if self.session and self.scene.model in MODELS else tr("There is no model switch for this model.")
        for label, widgets, reason, text in (
            (self.lbl_kind, tuple(self.seg_kind._buttons_dict.values()), kind_reason, tr("Type")),
            (self.lbl_model, (self.menu_model,), model_reason, tr("Model")),
        ):
            label.configure(text=f"{text} 🔒" if reason else text, text_color=WARNING_COLOR if reason else ("gray10", "gray90"))
            for widget in (label, *widgets):
                if not hasattr(widget, "_lock_tip"):
                    widget._lock_tip = Tooltip(widget, delay=HELP_DELAY)
                help_text = self._header_help.get(widget, "")
                widget._lock_tip.text = f"{reason}\n\n{help_text}" if reason and help_text else reason or help_text

    def _update_kind_switch(self):
        """Grey out the SCENE segment while the ALL file is in Cine EI mode, and the USER segment where there is no user menu for the model."""
        possible = self._scene_possible()
        try:
            self.seg_kind._buttons_dict["SCENE"].configure(state="normal" if possible else "disabled")
            user_ok = bool(self.session) and self.session.can_reach("user")
            self.seg_kind._buttons_dict["USER"].configure(state="normal" if user_ok else "disabled")
        except (AttributeError, KeyError, tk.TclError):
            return
        self.lbl_scene_hint.configure(text="" if possible else tr("SCENE not possible: SCENE files exist in Custom mode only"))
        self._update_lock_marks()

    def _set_enabled(self, widget, enabled: bool):
        """Enable/disable all input widgets inside a row; widgets that are read-only by design stay read-only."""
        stack = [widget]
        while stack:
            w = stack.pop()
            stack.extend(w.winfo_children())
            if not isinstance(w, (tk.Entry, ctk.CTkEntry, ctk.CTkOptionMenu, ctk.CTkCheckBox, ctk.CTkButton)):
                continue
            if isinstance(w, tk.Entry) and isinstance(w.master, ctk.CTkEntry):
                continue     # the inner entry follows its CTkEntry; handling it too stored the already disabled state and left it disabled after the unlock
            try:
                state = str(w.cget("state"))
            except tk.TclError:
                continue
            if not enabled:
                if not hasattr(w, "_state_before_lock"):
                    w._state_before_lock = state
                if isinstance(w, tk.Entry):
                    w.configure(disabledforeground="#8a8a8a", disabledbackground=self._c["entry"])
                w.configure(state="disabled")
            elif hasattr(w, "_state_before_lock"):
                w.configure(state=w._state_before_lock)
                del w._state_before_lock

    @staticmethod
    def _lock_matches(lock: dict, subgroup: str) -> bool:
        """A group lock names a sub-group exactly ("subgroup") or by its beginning ("subgroup_prefix", e.g. the whole Paint menu)."""
        if "subgroup" in lock:
            return subgroup == lock["subgroup"]
        return subgroup.startswith(lock["subgroup_prefix"])

    def _unlock_rows(self, keys: set):
        """Make the locked rows that show one of the parameters `keys` usable again (the next _apply_locks locks what the current values lock)."""
        for key, row in self._rows.items():
            if row.get("locked") and (key in keys or keys & set(getattr(row["widget"], "_derived_deps", ()))):
                row["locked"] = False
                self._set_enabled(row["widget"], True)
                row["label"].configure(fg=self._c["label"])

    def _reorder_sub(self, sub: dict):
        """Rows that can be used move to the top of the sub-group, greyed-out rows follow below a divider (the order inside each part stays the menu order)."""
        divider = sub.get("divider")
        if divider is None:
            return
        rows = [(key, self._rows[key]) for key in sub["keys"] if self._rows.get(key) and self._rows[key].get("label") is not None]
        active = [(k, r) for k, r in rows if not r.get("locked")]
        locked = [(k, r) for k, r in rows if r.get("locked")]
        position = 1
        for part in (active, locked):
            if part is locked and active and locked:
                divider.grid(row=position, column=0, columnspan=2, sticky="w", padx=self._sc(10), pady=(self._sc(8), self._sc(2)))
                position += 1
            for _key, row in part:
                for widget in (row["label"], row.get("outer") or row["widget"]):
                    shown = widget.winfo_manager() == "grid"
                    widget.grid_configure(row=position)
                    if not shown:
                        widget.grid_remove()          # a row hidden by a filter or a collapsed sub-group stays hidden
                position += 1
        hide = not (active and locked) or self._filter_active() or sub["title"] in self._sub_collapsed
        if hide:
            divider.grid_remove()

    def _lock_when_holds(self, cond: dict) -> bool:
        """Condition of a lock: {"id", "field", "in"} on one field (an unknown value never locks), or {"all": [...]} / {"any": [...]} of such conditions."""
        if "all" in cond:
            return all(self._lock_when_holds(c) for c in cond["all"])
        if "any" in cond:
            return any(self._lock_when_holds(c) for c in cond["any"])
        value = self._field_value(cond["id"], cond.get("field", 0))
        return value is not None and value in cond["in"]

    def _apply_locks(self):
        """Grey out whole sub-groups while a lock condition holds (e.g. the Paint menu in Cine EI mode, Gamma while it is Off).

        Locks can overlap: a row stays locked while any of them applies. "except" lists rows that stay usable (the switch itself).
        """
        row_reason: dict[str, str] = {}
        sub_reason: dict[str, str] = {}
        for lock in self.locks:
            if not self._lock_when_holds(lock["when"]):
                continue
            if "ids" in lock:        # lock of single rows (e.g. a level that depends on its own On/Off switch)
                for key in lock["ids"]:
                    if key in self._rows:
                        row_reason.setdefault(key, lock["reason"])
                continue
            exempt = set(lock.get("except", []))
            for key, row in self._rows.items():
                info = row["info"]
                if info and self._lock_matches(lock, info.get("subgroup", "")) and key not in exempt:
                    row_reason.setdefault(key, lock["reason"])
            for sub in self._subheads:
                if self._lock_matches(lock, sub["title"]):
                    sub_reason.setdefault(sub["title"], lock["reason"])
        group_locks = [lock for lock in self.locks if "subgroup_prefix" in lock or "subgroup" in lock]
        lock_ids = {key for lock in self.locks for key in lock.get("ids", [])}
        for key, row in self._rows.items():
            locked = key in row_reason
            info = row["info"]
            if row.get("lazy") or not info or not (key in lock_ids or any(self._lock_matches(lock, info.get("subgroup", "")) for lock in group_locks)) or bool(row.get("locked")) == locked:
                continue
            row["locked"] = locked
            self._set_enabled(row["widget"], not locked)
            row["label"].configure(fg="#7a7a7a" if locked else self._c["label"])
        for sub in self._subheads:
            self._reorder_sub(sub)
        for sub in self._subheads:
            if any(self._lock_matches(lock, sub["title"]) for lock in group_locks):
                reason = sub_reason.get(sub["title"])
                sub["suffix"] = f"   –   {reason}" if reason else ""
                self._set_sub_text(sub)
                sub["label"].configure(fg="#7a7a7a" if reason else self._c["accent"])

    def _set_values(self, key: str, values: dict[str, str]):
        """Set complete values of other parameters (used to bring remembered values back) as part of the current history step."""
        busy = self._busy
        self._busy = True
        try:
            for other, value in values.items():
                var = self.vars.get(other)
                if var is None or var.get() == value:
                    continue
                var.set(value)
                refresh = getattr(self.entries.get(other), "_refresh", None)
                if refresh:
                    refresh()
        finally:
            self._busy = busy
        self._record(key, merge=True)
        self._update_warnings()

    def _packed_slots(self, changes: dict) -> dict[str, str]:
        """The 20 slots of a user menu with ``changes`` applied, closed up: the filled slots in their order from the first slot on, the empty ones behind them
        (the camera fills the user menu from the front without gaps). Returns the slots whose value differs from the current one."""
        ids = [f"{n:05d}" for n in range(1, USER_SLOTS + 1)]
        if self.kind != "user" or any(i not in self.vars for i in ids):
            return {}
        current = {i: changes.get(i, self.vars[i].get()) for i in ids}
        filled = [v for v in (current[i] for i in ids) if v.split(",")[0].strip() not in ("0", "")]
        packed = {i: (filled[n] if n < len(filled) else "0,0") for n, i in enumerate(ids)}
        return {i: v for i, v in packed.items() if self.vars[i].get() != v or changes.get(i, v) != v}

    def _user_flag_changes(self, slot: str, old_code: str, new_code: str) -> dict[str, str]:
        """The sub-element flags (IDs from 00106) of an item that comes into the user menu are switched on (the camera asks which sub-elements to take along;
        all of them is the default). Taking an item out leaves its flags as they are (the camera keeps them). An item whose flags are not known is reported:
        the camera may then miss its sub-elements."""
        flags = load_user_menu_flags()
        new = int(new_code) - USER_MENU_BASE if new_code.lstrip("-").isdigit() and int(new_code) >= USER_MENU_BASE else None
        if new is not None and new not in flags:
            self.lbl_switch.configure(text=tr("The sub-element flags of this menu item are not known yet: they stay as they are, the camera may ask for them or ignore the entry."))
        return {fid: "1" for fid in flags.get(new, []) if fid in self.vars}

    def _warnings(self) -> list[str]:
        out = []
        for key, widget in self.entries.items():
            fn = getattr(widget, "_warning", None)
            if fn:
                msg = fn()
                if msg:
                    out.append(f"{key}: {msg}")
        return out

    @lazy
    def _update_warnings(self):
        self._refresh_availability()   # the options that are possible depend on the other values
        for refresh in list(self._user_slot_updaters.values()):      # the user menu slots grey out the items that sit in another slot
            try:
                refresh()
            except tk.TclError:
                pass
        warnings = self._warnings()
        self.lbl_warn.configure(text=("⚠ " + "\n⚠ ".join(warnings)) if warnings else "")
        if warnings:
            self.lbl_warn.grid()
        else:
            self.lbl_warn.grid_remove()
        self._sync_messages()

    @lazy
    def _update_history_buttons(self):
        self.btn_undo.configure(state="normal" if self._hpos > 0 else "disabled")
        self.btn_redo.configure(state="normal" if 0 <= self._hpos < len(self._hist) - 1 else "disabled")
        self._update_title()
        self._update_warnings()

    def _step_history(self, delta: int):
        target = self._hpos + delta
        if not self.scene or not 0 <= target < len(self._hist):
            return
        self._hpos = target
        self._last_key = None
        self._restore(self._hist[target])
        self._update_history_buttons()

    def undo(self):
        self._step_history(-1)

    def redo(self):
        self._step_history(+1)

    # -- file type (SCENE / ALL), number and file name --------------------------- #
    def _ext(self) -> str:
        return EXT_OF_KIND[self.kind]

    def _file_label(self) -> str:
        """File name shown in the title: NNN.ALL / NNN.SCENE from the number, else the loaded file name."""
        s = self.scene
        if not s:
            return ""
        if len(s.number) == 3:
            return f"{s.number}{self._ext()}"
        if s.path and s.path.suffix.lower() == self._ext().lower():
            return s.path.name
        return f"new{self._ext()}"

    def _target_path(self) -> Path | None:
        """Where Save writes to: folder of the loaded/saved file + number + extension of the current file type."""
        s = self.scene
        folder = s.path.parent if s.path else self._last_dir
        if folder is None:
            return None
        if len(s.number) == 3:
            return folder / f"{s.number}{self._ext()}"
        if s.path and s.path.suffix.lower() == self._ext().lower():
            return s.path
        return None

    def _on_number(self, *_a):
        value = self.var_number.get()
        clean = "".join(ch for ch in value if ch.isdigit())[:3]
        if clean != value:
            self.var_number.set(clean)
            return
        if self._busy or self.scene is None:
            return
        self._record("__number__")

    def _pad_number(self):
        value = self.var_number.get()
        if value:
            self.var_number.set(value.zfill(3))

    def _apply_kind(self, kind: str):
        """Make SCENE or ALL the current file type (parameter database and header state)."""
        self.kind = kind
        self.param_db = load_param_db(kind)
        self.locks = load_param_locks(kind)
        models = param_db_models(kind)
        if models is not None and self.scene.model not in models:
            self.param_db = {}
            self.locks = []
        if self.session:
            self.session.db = self.param_db

    def _switch_kind(self, label: str):
        target = label.lower()
        if not self.session or target == self.kind:
            return
        if not self.session.can_reach(target) or (target == "scene" and not self._scene_possible()):
            self.var_kind.set(self.kind.upper())
            return
        self._collect()
        was_user = self.kind == "user"
        r = self.session.switch_kind(target)
        self._apply_kind(target)
        self._populate()
        self._record("__kind__", force_new=True)
        if target == "user" or was_user:
            self.lbl_switch.configure(text=tr("Type {type}: the user menu is a file of its own, no values are carried over{template}. Switching back restores the original values. Saving writes {file}.").format(
                type=target.upper(), file=self._file_label(), template=tr(" (the other values come from the template)") if r["template"] else ""))
            return
        parts = [tr("{n} values taken over").format(n=r["copied"])]
        if r["unmapped"]:
            parts.append(tr("{n} parameters without a counterpart in the other type (kept stored)").format(n=r["unmapped"]))
        if r["template"]:
            parts.append(tr("remaining values from the template"))
        self.lbl_switch.configure(text=tr("Type {type}: {parts}. Switching back restores the original values. Saving writes {file}.").format(
            type=target.upper(), parts="; ".join(parts), file=self._file_label()))

    def import_plan(self, path: Path) -> tuple[list[dict], str, str]:
        """Read a SCENE/ALL file (any model) and list what can go into the current file. Returns (items, reason, source text)."""
        ext = Path(path).suffix.lower()
        if ext not in LOADERS:
            return [], tr("Unknown file type {ext}.").format(ext=repr(Path(path).suffix)), ""
        try:
            src = LOADERS[ext](Path(path))
        except (SceneFileError, OSError) as exc:
            return [], tr("The file could not be read:\n{error}").format(error=exc), ""
        self._collect()
        items, reason = import_candidates(
            src, KIND_OF_EXT[ext], self.scene.params, self.kind, self.scene.model, self.param_db, self.rules
        )
        return items, reason, f"{Path(path).name} ({EXT_OF_KIND[KIND_OF_EXT[ext]]}, {src.model})"

    def show_diff(self, items: list[dict], source_text: str, invisible: bool = False, parent=None):
        """Difference view of the current file against another file (the items come from import_plan); `parent` = the window it is opened from."""
        self._collect()
        rows = build_diff_rows(items, self.scene.params, self.param_db, user=self.kind == "user")
        dialog = DiffDialog(self, rows, source_text, invisible=invisible, parent=parent)
        if not invisible:
            dialog.after(50, dialog.grab_set)
            dialog.after(80, dialog.lift)
            self.wait_window(dialog)
        return dialog

    def compare_file(self):
        if not self.scene:
            return
        path = self._ask_open_file(tr("Compare with…"), [("Sony SCENE/ALL/USER File", "*.SCENE *.ALL *.USER"), (tr("All files"), "*.*")])
        if not path:
            return
        items, reason, source = self.import_plan(Path(path))
        if not items:
            messagebox.showinfo(APP_NAME, reason or tr("Nothing can be imported from this file."))
            return
        self.show_diff(items, source)

    def import_file(self):
        if not self.scene:
            return
        path = self._ask_open_file(tr("Import from…"), [("Sony SCENE/ALL/USER File", "*.SCENE *.ALL *.USER"), (tr("All files"), "*.*")])
        if not path:
            return
        items, reason, source = self.import_plan(Path(path))
        if not items:
            messagebox.showinfo(APP_NAME, reason or tr("Nothing can be imported from this file."))
            return
        if self.kind == "user":      # a user menu: whole menu items (with their sub-elements) instead of single IDs
            self._import_user_items(Path(path), items, source)
            return
        dialog = ImportDialog(self, items, source)
        dialog.after(50, dialog.grab_set)
        self.wait_window(dialog)
        if dialog.result:
            self.apply_import(dialog.result)

    def _import_user_items(self, path: Path, items: list[dict], source: str, invisible: bool = False):
        """Import of menu items from another user menu file (see UserImportDialog); one undo step."""
        src = LOADERS[path.suffix.lower()](path)
        theirs = user_menu_items_of(src.params)
        if not theirs:
            messagebox.showinfo(APP_NAME, tr("This user menu file has no menu items."))
            return None
        self._user_import_diff_items = items
        present = {i["number"] for i in user_menu_items_of({k: v.get() for k, v in self.vars.items()})}
        dialog = UserImportDialog(self, theirs, present, source, invisible=invisible,
                                  validate=lambda chosen, mode: self._user_import_problem(src.params, chosen, mode))
        if invisible:
            return dialog
        dialog.after(50, dialog.grab_set)
        self.wait_window(dialog)
        if dialog.result and dialog.result[0]:
            self.apply_user_import(src.params, *dialog.result)
        return dialog

    def _user_import_problem(self, src_params: dict, chosen: list[dict], mode: str) -> str:
        """Why the chosen items cannot go into the menu this way ('' if they can): the camera fills the slots from the front without gaps."""
        self._collect()
        _values, report = plan_user_import(src_params, {k: v.get() for k, v in self.vars.items()}, chosen, mode)
        if report["gap"]:
            return tr("The camera fills the user menu from the first slot on without gaps: slots {slots} would stay empty. Append the items instead, or also take over the items in between.").format(
                slots=slot_ranges(report["gap"]))
        return ""

    def apply_user_import(self, src_params: dict, chosen: list[dict], mode: str) -> dict:
        """Take the chosen menu items of another user menu file over into the current one (own slots or appended); one undo step."""
        self._collect()
        current = {k: v.get() for k, v in self.vars.items()}
        values, report = plan_user_import(src_params, current, chosen, mode)
        if report["gap"]:      # never write a menu with gaps
            self.lbl_switch.configure(text=self._user_import_problem(src_params, chosen, mode))
            return report
        changed = {k: v for k, v in values.items() if k in self.vars and self.vars[k].get() != v}
        if changed:
            self._set_values("__import__", changed)
            self._last_key = None
        text = tr("Import: {n} menu items taken over.").format(n=report["placed"])
        if report["replaced"]:
            text += " " + tr("{n} filled slots were replaced.").format(n=report["replaced"])
        if report["dropped"]:
            text += " " + tr("{n} items did not fit into the 20 slots.").format(n=report["dropped"])
        if report["skipped"]:
            text += " " + tr("{n} items were left out because they are in the menu already (every item can be there once only).").format(n=report["skipped"])
        if report["no_flags"]:
            text += " " + tr("{n} items have no known sub-element flags: those stay as they are.").format(n=report["no_flags"])
        self.lbl_switch.configure(text=text + " " + tr("Undo reverts the whole import."))
        return report

    def apply_import(self, items: list[dict]) -> int:
        """Write the chosen values into the current file as one undo step. Returns how many values changed."""
        values = {i["tid"]: i["new"] for i in items if i["tid"] in self.vars and self.vars[i["tid"]].get() != i["new"]}
        if values:
            self._set_values("__import__", values)
            self._last_key = None   # own undo step
        self.lbl_switch.configure(text=tr("Import: {n} values taken over ({same} were already equal). Undo reverts the whole import.").format(n=len(values), same=len(items) - len(values)))
        return len(values)

    def bring_to_front(self):
        """Put the window above all other windows and give it the focus (used once at the start). Windows does not let a program take the foreground by
        itself in every case: the window is made 'topmost' for a moment (which puts it on top of the stack in any case) and the focus is asked for."""
        try:
            if self.state() == "iconic":
                self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.focus_force()
            self.after(400, lambda: self.attributes("-topmost", False))      # (not for good: the window must not stay above the others)
        except tk.TclError:
            pass

    def _switch_model(self, target: str):
        if not self.session or target == self.scene.model:
            return
        self._collect()
        r = self.session.switch(target)
        self._populate()
        self._record("__switch__", force_new=True)
        parts = [tr("{n} values taken over").format(n=r["copied"])]
        if r["kept"]:
            parts.append(tr("{n} model specific or not transferable (the value of the target model stays)").format(n=r["kept"]))
        if r["hidden"]:
            parts.append(tr("{n} parameters do not exist on the {model} (kept stored)").format(n=r["hidden"], model=target))
        if r["added"]:
            parts.append(tr("{n} new parameters (default values)").format(n=r["added"]))
        if not r["template"] and not self.session.store.get(f"{self.kind}:{target}"):
            parts.append(tr("no template found"))
        self.lbl_switch.configure(text=tr("Switch to {model}: {parts}. Switching back restores the original values.").format(model=target, parts="; ".join(parts)))

    def _build_multichoice_widget(self, key: str, var: tk.StringVar, spec: dict):
        """Dropdowns that each set several fields of one value (e.g. resolution = width + height).

        Known combinations are shown as text, anything else as the raw numbers. "autoset" rules fill dependent fields
        for combinations that are known from sample files.
        """
        selectors, autoset = spec["selectors"], spec.get("autoset", [])
        if SHOW_RAW_VALUES:        # display copies: index (or raw value) in brackets behind the text; the database stays as it is
            selectors = [dict(sel, options=[dict(o, label=index_label(o["label"]) + (f" ({o['values'][sel['raw_field']]})" if sel.get("raw_field") else ""))
                                            for o in sel["options"]]) for sel in selectors]
        needed = max(int(i) for sel in selectors for o in sel["options"] for i in o["values"])
        if len(var.get().split(",")) <= needed:
            return None

        def parts():
            return [p.strip() for p in var.get().split(",")]

        def matches(values, cur):
            return all(cur[int(i)] == v for i, v in values.items())

        def current_label(sel, cur):
            gate = sel.get("only_when")
            if gate and cur[int(gate["field"])] not in gate["values"]:
                return gate.get("label", "–")
            for o in sel["options"]:
                if matches(o["values"], cur):
                    return o["label"]
            idx = sorted({int(i) for o in sel["options"] for i in o["values"]})
            return tr("unknown: ") + "/".join(cur[i] for i in idx)

        def listed(sel, cur):
            """Options shown in the dropdown of a selector (a selector with filter_field lists only the options of the current value)."""
            field = sel.get("filter_field")
            if field is None:
                return sel["options"]
            return [o for o in sel["options"] if o["values"][field] == cur[int(field)]]

        def write(new_parts):
            items = var.get().split(",")
            for i, v in enumerate(new_parts):
                lead = items[i][: len(items[i]) - len(items[i].lstrip())]
                items[i] = lead + v
            var.set(",".join(items))

        frame = ctk.CTkFrame(self._row_parent, fg_color="transparent", border_width=0, border_color=CHANGED_COLOR)
        menus: list = []
        hint = ctk.CTkLabel(frame, text="", text_color="gray", wraplength=430, justify="left")

        def warning() -> str:
            """Plausibility checks from the spec; returns a message or an empty string."""
            cur = parts()
            for check in spec.get("checks", []):
                if check["type"] == "interlaced_max_fps":
                    try:
                        fps = int(cur[check["num_field"]]) / int(cur[check["den_field"]])
                    except (ValueError, ZeroDivisionError, IndexError):
                        continue
                    if cur[check["scan_field"]] == check["interlaced_value"] and fps <= check["fps"] + 0.001:
                        return check["message"]
                elif check["type"] == "raw_output_needs_scan":
                    scan_var = self.vars.get(check["scan_id"])
                    if scan_var is None or cur[check["codec_field"]] not in check["raw_codecs"]:
                        continue
                    scan_mode = scan_var.get().split(",")[0].strip()
                    out = cur[check["raw_field"]]
                    if out in check["k4_values"] and scan_mode != check["normal"]:
                        return check["message_4k"]
                    if out in check["k2_values"] and scan_mode == check["normal"]:
                        return check["message_2k"]
            for sel in selectors:       # the chosen option must be possible in the current state
                for o in sel["options"]:
                    if matches(o["values"], cur):
                        ok, reason = self._option_state(o.get("requires"))
                        if not ok:
                            return f"{o['label']}: {reason}"
                        break
            return ""

        def availability():
            cur = parts()
            for sel, menu in menus:
                label = current_label(sel, cur)
                shown = listed(sel, cur)
                labels = [o["label"] for o in shown]
                labels += [] if label in labels else [label]
                disabled = {}
                for o in shown:
                    ok, reason = self._option_state(o.get("requires"))
                    if not ok:
                        disabled[o["label"]] = reason
                self._fill_menu(menu, labels, disabled)

        def refresh():
            cur = parts()
            for sel, menu in menus:
                menu.set(current_label(sel, cur))
            availability()
            rule_hit = next((r for r in autoset if matches(r["when"], cur)), None)
            warn = warning()
            if warn:
                hint.configure(text=warn, text_color=WARNING_COLOR)
            elif rule_hit and all(cur[int(i)] == v for i, v in rule_hit["set"].items()):
                hint.configure(text=tr("Combination known from files."), text_color="gray")
            elif rule_hit:
                hint.configure(text=tr("The format index does not match the known combination."), text_color="gray")
            else:
                hint.configure(
                    text=tr("Combination not known from files; format index and codec fields unchecked."), text_color="gray"
                )

        def make(sel, cell):
            def pick(label):
                option = next((o for o in listed(sel, parts()) if o["label"] == label), None)
                if option is None:
                    return
                if sel.get("on_pick") == "format_for_codec":
                    # a codec choice means: take a format of that codec, preferably the same resolution and frame rate
                    cur = parts()
                    formats = next(x for x in selectors if x.get("filter_field"))
                    field = formats["filter_field"]
                    candidates = [o for o in formats["options"] if o["values"][field] == option["values"][field]]
                    if not candidates:
                        return
                    option = next((o for o in candidates if all(o["values"].get(i) == cur[int(i)] for i in "01234")), candidates[0])
                self._last_key = None   # every dropdown choice is its own undo step
                new = parts()
                for i, v in option["values"].items():
                    new[int(i)] = v
                rule_hit = next((r for r in autoset if matches(r["when"], new)), None)
                if rule_hit:
                    for i, v in rule_hit["set"].items():
                        new[int(i)] = v
                write(new)
                self._apply_companions(key, option.get("companions"))
                refresh()

            readonly = sel.get("readonly", False)  # read-only selectors only display what follows from the other fields
            menu = ctk.CTkOptionMenu(
                cell, values=[o["label"] for o in listed(sel, parts())], width=self._menu_width([o["label"] for o in sel["options"]], sel.get("width", 230)),
                dynamic_resizing=False,
                command=None if readonly else pick, state="disabled" if readonly else "normal",
            )
            menu.pack()
            menus.append((sel, menu))

        per_row = spec.get("per_row", 2)
        for n, sel in enumerate(selectors):
            cell = ctk.CTkFrame(frame, fg_color="transparent")
            cell.grid(row=n // per_row, column=n % per_row, padx=4, pady=2, sticky="w")
            ctk.CTkLabel(cell, text=sel["label"], text_color="gray").pack(anchor="w")
            make(sel, cell)
        last = (len(selectors) - 1) // per_row + 1
        hint.grid(row=last, column=0, columnspan=per_row, sticky="w", padx=4)
        raw = ctk.CTkLabel(frame, text=tr("Raw value: {value}").format(value=var.get()), text_color="gray", wraplength=430, justify="left")
        raw.grid(row=last + 1, column=0, columnspan=per_row, sticky="w", padx=4)
        if spec.get("note"):
            note = InfoLabel(frame)
            note.set_info(spec["note"])
            note.grid(row=last + 2, column=0, columnspan=per_row, sticky="w", padx=4)

        def on_write(*_a):
            raw.configure(text=tr("Raw value: {value}").format(value=var.get()))

        var.trace_add("write", on_write)
        frame._refresh = refresh
        frame._availability = availability
        frame._warning = warning
        natural = [menu.cget("width") for _sel, menu in menus]

        def relayout(available: int):
            """A narrow window shortens the dropdowns and the texts to the room that is left (they cannot wrap)."""
            room = max(120, available / frame._get_widget_scaling() - 12)
            for (_sel, menu), width in zip(menus, natural):
                menu.configure(width=min(width, room))
            for label in (hint, raw):
                label.configure(wraplength=min(430, room))

        frame._relayout = relayout
        self._add_reflow(frame)
        refresh()
        return frame

    def _on_edit(self, key: str):
        mirror = (self.param_db.get(key) or {}).get("mirror")
        if mirror and not self._busy and mirror in self.vars and self.vars[mirror].get() != self.vars[key].get():
            self._busy = True       # the camera writes some settings twice (a copy in another ID): the copy follows, as part of the same undo step
            try:
                self.vars[mirror].set(self.vars[key].get())
            finally:
                self._busy = False
        if not self._busy and not self._record(key):
            self._update_warnings()      # (a new history step has done it already)
        if self.var_changed.get() and not self._busy:
            self._schedule_filter()
        self._paint_mark(key)
        if not self._bulk and (key == DISPLAY_FLAGS_ID or key in MARKER_IDS):
            self._refresh_vf_preview()      # the display preview follows edits in the table

    def _paint_mark(self, key: str):
        """Yellow frame of a row while its value differs from the loaded file. A dropdown that is a combination of several parameters
        (Gamma Category with its select) counts as changed when any of them is."""
        widget = self.entries.get(key)
        if widget is None:      # row of a collapsed block that is not built yet (marked when it is built)
            return
        ids = {key} | set(getattr(widget, "_derived_deps", ()))
        changed = any(self.vars[pid].get() != self.original.get(pid) for pid in ids if pid in self.vars)
        if getattr(widget, "_shown_changed", None) == changed:
            return
        widget._shown_changed = changed
        if isinstance(widget, ctk.CTkFrame) and hasattr(widget, "_mark"):
            widget._mark.configure(border_color=CHANGED_COLOR if changed else self._c["card"])
        elif isinstance(widget, ctk.CTkFrame):
            widget.configure(border_width=2 if changed else 0)
        else:
            widget.configure(highlightbackground=CHANGED_COLOR if changed else self._c["border"])

    def _collect(self):
        self.scene.name = self.var_name.get()
        self.scene.number = self.var_number.get()
        for key, var in self.vars.items():
            self.scene.params[key] = var.get()

    def save(self):
        if not self.scene:
            return
        self._collect()
        target = self._target_path()
        if target is None:
            self.save_as()
        else:
            self._write(target)

    def save_as(self):
        if not self.scene:
            return
        self._collect()
        folder = self.scene.path.parent if self.scene.path else self._last_dir
        path = filedialog.asksaveasfilename(
            title=tr("Save file"),
            defaultextension=self._ext(),
            initialfile=self._file_label(),
            initialdir=str(folder) if folder else None,
            filetypes=[(FILE_TYPES[self._ext().lower()], f"*{self._ext()}")],
        )
        if path:
            self._write(Path(path))

    def _write(self, path: Path):
        self._collect()
        warnings = self._warnings()
        if warnings and not messagebox.askyesno(
            APP_NAME, tr("The file contains implausible values:\n\n{warnings}\n\nSave anyway?").format(warnings="\n".join(warnings))
        ):
            return
        loaded = self.scene.path
        if path.exists() and not (loaded and path.resolve() == loaded.resolve()) and not messagebox.askyesno(
            APP_NAME, tr("{name} already exists in this folder. Overwrite?").format(name=path.name)
        ):
            return
        try:
            self.scene.save(path)
        except (OSError, UnicodeEncodeError) as exc:      # (a character the file format has no code for)
            messagebox.showerror(APP_NAME, tr("Saving failed:\n{error}").format(error=exc))
            return
        self.scene.number = path.stem if len(path.stem) == 3 and path.stem.isdigit() else self.scene.number
        self._last_dir = path.parent
        save_settings(last_dir=str(path.parent))
        self._remember_recent(path)
        if self._can_refresh_in_place():      # the table shows these values already: only the marks of the changed rows go
            self._refresh_in_place(reset_original=True)
            self._table_footer()
        else:
            self._populate()
        self.lbl_status.configure(text=tr("Saved: {path}").format(path=path))
        self._bars_changed()
        self._saved = self._state_key()
        self._update_title()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="SonyConfigEditor",
        description=tr("Reads, converts and writes configuration files of Sony cinema cameras (.SCENE, .ALL, .USER)."),
    )
    parser.add_argument("file", nargs="?", type=Path, help=tr("File to open at start-up (*.SCENE, *.ALL, *.USER)"))
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {_version} ({_date})")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    init_language()
    args = parse_args(argv)
    if args.file is not None and not args.file.is_file():
        print(tr("File not found: {file}").format(file=args.file), file=sys.stderr)
        return 2
    app = App()
    if args.file is not None:
        app.after(100, lambda: app.open_path(args.file))
    app.after(150, app.bring_to_front)      # on start the window is above all other windows (only here: the tests create the window without this)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
