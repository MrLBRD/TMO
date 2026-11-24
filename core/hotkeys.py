"""Touches du mini-clavier pour valider un article sans souris (Windows, hors focus).

Le mini-clavier 3 touches (HID, mémoire embarquée) envoie des combinaisons fixes :
- `Alt+Shift+P` : impression de l'étiquette, captée par l'extension Chrome
  (`chrome.commands`, global) — inchangée ;
- `Alt+Shift+V` : valider l'article en cours (toute sa quantité restante) ;
- `Alt+Shift+S` : passer à l'article suivant.

TMO capte les deux dernières avec `RegisterHotKey` (API Windows, sans dépendance) :
elles marchent même quand Chrome a le focus. Une combinaison déjà prise par un autre
logiciel est refusée par Windows ; elle est alors notée dans tmo.log (`failed`).
"""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .product_check import OrderCheck, Verdict

log = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000  # touche maintenue : un seul événement
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

ACTION_VALIDATE = "validate"
ACTION_NEXT = "next"

# Jamais Alt+Shift+P ni Alt+Shift+L (extension Chrome) : RegisterHotKey est exclusif.
HOTKEYS: dict[str, str] = {
    ACTION_VALIDATE: "Alt+Shift+V",
    ACTION_NEXT: "Alt+Shift+S",
}

_MODIFIERS = {"alt": MOD_ALT, "shift": MOD_SHIFT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL, "win": MOD_WIN}


def parse_combo(text: str) -> tuple[int, int]:
    """`"Alt+Shift+V"` → (modificateurs, code de touche virtuelle Windows)."""
    *mods, key = [t.strip() for t in text.split("+")]
    if len(key) != 1 or not key.isalnum() or not key.isascii():
        raise ValueError(f"touche non prise en charge : {text}")
    flags = 0
    for m in mods:
        if m.lower() not in _MODIFIERS:
            raise ValueError(f"modificateur inconnu : {m}")
        flags |= _MODIFIERS[m.lower()]
    return flags, ord(key.upper())


def dispatch(action: str, check: "OrderCheck") -> "Verdict | None":
    if action == ACTION_VALIDATE:
        return check.validate_current()
    if action == ACTION_NEXT:
        return check.next_line()
    return None


class GlobalHotkeys:
    """Écoute les combinaisons de HOTKEYS dans un thread daemon ; actions dans `actions`."""

    def __init__(self) -> None:
        self.actions: queue.Queue[str] = queue.Queue()
        self.failed: list[str] = []
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()

    def start(self) -> bool:
        if os.name != "nt":
            return False
        self._thread = threading.Thread(target=self._run, name="tmo_hotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2)
        return True

    def stop(self) -> None:
        if self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
            self._thread_id = None

    def _run(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        self._thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId())
        ids: dict[int, str] = {}
        for hotkey_id, (action, combo) in enumerate(HOTKEYS.items(), start=1):
            mods, vk = parse_combo(combo)
            if user32.RegisterHotKey(None, hotkey_id, mods | MOD_NOREPEAT, vk):
                ids[hotkey_id] = action
            else:
                self.failed.append(combo)
                log.warning("hotkey_register_failed combo=%s", combo)
        self._ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and int(msg.wParam) in ids:
                    self.actions.put(ids[int(msg.wParam)])
        finally:
            for hotkey_id in ids:
                user32.UnregisterHotKey(None, hotkey_id)
