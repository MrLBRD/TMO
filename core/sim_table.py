"""Table de préparation virtuelle (simulateur Mac, `TMO_SIMULATION=1` seulement).

Remplace le papier et la douchette : pour chaque commande du scénario, le ticket imprimé et
les articles posés sur la table (avec des pièges : mauvaise taille, article d'une autre
commande). Un clic = la douchette bipe ce code dans TMO, par le même chemin que la douchette
clavier (`TmoApp._start_from_raw`). Jamais chargé sur le poste Windows.

Scénario (`TMO_SIM_SCENARIO`, écrit par le lanceur du simulateur) :
{"orders": [{"id", "date", "customer", "country", "carrier",
             "items": [{"name", "size", "qty", "sku", "ean", "scannable", "photo"}],
             "traps": [{… mêmes champs …, "trap": "Mauvaise taille" | "Autre commande"}]}]}
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable

import customtkinter as ctk
import cv2
from customtkinter import CTkImage
from PIL import Image

HELP = "Clique sur le ticket, puis sur les articles, comme si tu les bipais."
TONES = {"bleu": "#236CFF", "vert": "#19b97a", "rouge": "#f0504a", "ambre": "#f5a524"}
TICKET_WIDTH = 34  # caractères, comme le ticket imprimé (police à chasse fixe)


def load_scenario(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = data.get("orders") if isinstance(data, dict) else None
    if not isinstance(orders, list) or not orders:
        raise ValueError("scénario sans commande")
    return orders


def ticket_text(order: dict) -> str:
    """Texte du ticket, mise en page de TicketPrinter (printer.ts) en plus court."""
    w = TICKET_WIDTH
    rule = "-" * w
    head = f"{order['id']}   {short_carrier(order.get('carrier', ''))}".strip()
    qty = sum(int(i.get("qty") or 0) for i in order["items"])
    lines = ["+" + "-" * (w - 2) + "+", "|" + head.center(w - 2) + "|", "+" + "-" * (w - 2) + "+",
             f"Univers Crampons   {order.get('country', '')}".center(w), rule,
             order.get("date", ""), order.get("customer", ""), rule,
             (f"{qty} Articles" if qty > 1 else f"{qty} Article").center(w), rule]
    for item in order["items"]:
        lines += wrap(f"x{item['qty']} {item['name']}", w)
        lines += wrap(f"Ref : {item.get('sku', '')} - EAN : {item.get('ean', '')}", w)
        if item.get("size"):
            lines.append(f"[{item['size']}]")
        lines.append("")
    return "\n".join(lines).rstrip()


def short_carrier(name: str) -> str:
    low = name.lower()
    for key, label in (("pickup", "PICKUP"), ("relais", "RELAIS"), ("dpd", "DPD"), ("chrono", "CHRONO"), ("domicile", "DOMICILE")):
        if key in low:
            return label
    return name[:10].upper()


def wrap(text: str, width: int) -> list[str]:
    out, cur = [], ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > width:
            out.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    return out + ([cur] if cur else [])


def qr_image(text: str, size: int = 170) -> Image.Image:
    matrix = cv2.QRCodeEncoder.create().encode(text)
    return Image.fromarray(matrix).convert("RGB").resize((size, size), Image.NEAREST)


class SimTable(ctk.CTkToplevel):
    def __init__(
        self,
        parent: ctk.CTk,
        orders: list[dict],
        scan: Callable[[str], None],
        action: Callable[[str], None],
        recording_order: Callable[[], str | None],
        site_url: str,
    ) -> None:
        super().__init__(parent)
        self.orders = orders
        self.scan, self.action, self.recording_order = scan, action, recording_order
        self.site_url = site_url.rstrip("/")
        self.index = 0
        self.traces: dict[str, list[tuple[str, str]]] = {}
        self._images: list[CTkImage] = []  # garde les images en vie

        self.title("Table de préparation (SIMULATION)")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1300, sw - 500), min(980, sh - 60)
        self.geometry(f"{w}x{h}+490+20")
        self.configure(fg_color="#2b2f38")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 6))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(top, text=HELP, font=("Arial", 24, "bold"), text_color="#ffffff", anchor="w").grid(row=0, column=0, sticky="w")
        self.progress = ctk.CTkLabel(top, text="", font=("Arial", 22), text_color="#c9d2e3", anchor="w")
        self.progress.grid(row=1, column=0, sticky="w", pady=(2, 0))

        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.grid(row=1, column=0, sticky="nsew", padx=20)

        self.status = ctk.CTkLabel(self, text="", font=("Arial", 26, "bold"), height=56, corner_radius=10,
                                   fg_color="#3a404c", text_color="#ffffff")
        self.status.grid(row=2, column=0, sticky="ew", padx=20, pady=(8, 6))

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=3, column=0, sticky="ew", padx=20, pady=(4, 16))
        big = {"height": 64, "font": ("Arial", 24, "bold"), "corner_radius": 12}
        self.validate_btn = ctk.CTkButton(bar, text="Valider", fg_color="#19b97a", hover_color="#15a06a",
                                          text_color="#05281c", command=lambda: self._action("validate"), **big)
        self.validate_btn.pack(side="left", padx=(0, 12), ipadx=20)
        self.next_btn = ctk.CTkButton(bar, text="Suivant", fg_color="#4b5563", hover_color="#374151",
                                      command=lambda: self._action("next"), **big)
        self.next_btn.pack(side="left", ipadx=20)
        self.order_btn = ctk.CTkButton(bar, text="Commande suivante", fg_color="#236CFF", hover_color="#1A5FE8",
                                       command=self._next_order, **big)
        self.order_btn.pack(side="right", ipadx=20)

        self._render()

    # --- écrans -------------------------------------------------------------------

    def _clear(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()
        for i in range(len(self.orders) + 2):  # la grille de l'écran précédent ne doit pas rester
            self.body.grid_rowconfigure(i, weight=0)
            self.body.grid_columnconfigure(i, weight=0)
        self._images.clear()
        self._counts: dict[int, int] = {}

    def _render(self) -> None:
        self._clear()
        order = self.orders[self.index]
        self.progress.configure(text=f"Commande {self.index + 1} sur {len(self.orders)}")
        self.order_btn.configure(text="Voir le récap" if self.index == len(self.orders) - 1 else "Commande suivante")
        self._say("Commence par le ticket.", "#3a404c")

        self.body.grid_columnconfigure(1, weight=1)
        self.body.grid_rowconfigure(0, weight=1)
        self._ticket(order).grid(row=0, column=0, sticky="n", padx=(0, 18))

        table = ctk.CTkFrame(self.body, fg_color="#3b3227", corner_radius=14)  # le plan de travail
        table.grid(row=0, column=1, sticky="nsew")
        cards = [(a, None) for a in order["items"]] + [(t, t.get("trap")) for t in order.get("traps", [])]
        for n, (art, trap) in enumerate(cards):
            self._card(table, art, trap).grid(row=n // 3, column=n % 3, padx=10, pady=10, sticky="n")

    def _ticket(self, order: dict) -> ctk.CTkFrame:
        paper = ctk.CTkFrame(self.body, fg_color="#fdfdf8", corner_radius=4, cursor="hand2")
        ctk.CTkLabel(paper, text="TICKET", font=("Arial", 15, "bold"), text_color="#236CFF").pack(pady=(10, 0))
        ctk.CTkLabel(paper, text=ticket_text(order), font=("Menlo", 13), text_color="#111111",
                     justify="left", anchor="w").pack(padx=14, pady=(4, 6))
        img = CTkImage(light_image=qr_image(f"Tk-{order['id']}"), size=(170, 170))
        self._images.append(img)
        ctk.CTkLabel(paper, image=img, text="").pack()
        ctk.CTkLabel(paper, text=f"Tk-{order['id']}", font=("Menlo", 14), text_color="#111111").pack(pady=(0, 12))
        self._clickable(paper, lambda: self._scan_ticket(order))
        return paper

    def _card(self, parent: ctk.CTkFrame, art: dict, trap: str | None) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color="#ffffff", corner_radius=12, width=250, cursor="hand2",
                            border_width=4 if trap else 0, border_color="#f0504a")
        band = f"Piège : {trap.lower()}" if trap else (f"x{art['qty']} à mettre" if int(art.get("qty") or 1) > 1 else "")
        ctk.CTkLabel(card, text=band, font=("Arial", 16, "bold"), height=28, corner_radius=6,
                     fg_color="#f0504a" if trap else ("#236CFF" if band else "transparent"),
                     text_color="#ffffff").pack(fill="x", padx=8, pady=(8, 0))
        if art.get("photo") and Path(art["photo"]).exists():
            try:
                img = CTkImage(light_image=Image.open(art["photo"]).convert("RGB"), size=(150, 150))
                self._images.append(img)
                ctk.CTkLabel(card, image=img, text="").pack(pady=(6, 0))
            except OSError:
                pass
        ctk.CTkLabel(card, text=art["name"], font=("Arial", 15), text_color="#1d2330", wraplength=220,
                     justify="center").pack(padx=10, pady=(4, 0))
        ctk.CTkLabel(card, text=f"Taille {art['size']}" if art.get("size") else " ", font=("Arial", 24, "bold"),
                     text_color="#1d2330").pack()
        note = "Pas de code-barres" if not art.get("scannable") else " "
        ctk.CTkLabel(card, text=note, font=("Arial", 14, "bold"), text_color="#b45309").pack()
        count = ctk.CTkLabel(card, text=" ", font=("Arial", 14), text_color="#6b7280")
        count.pack(pady=(0, 8))
        self._clickable(card, lambda: self._scan_article(art, count))
        return card

    def _recap(self) -> None:
        self._clear()
        self.progress.configure(text="Récap : ce que TMO a envoyé au site")
        self.order_btn.configure(text="Recommencer")
        self._say("Fini. Ouvre une commande pour voir la trace dans WCBM.", "#19b97a")
        for n, order in enumerate(self.orders):
            oid = str(order["id"])
            row = ctk.CTkFrame(self.body, fg_color="#ffffff", corner_radius=10)
            row.grid(row=n, column=0, sticky="ew", pady=6)
            self.body.grid_columnconfigure(0, weight=1)
            done = self.traces.get(oid, [])
            text = f"Commande {oid} : " + (", ".join(t for t, _ in done) if done else "rien d'envoyé")
            ctk.CTkLabel(row, text=text, font=("Arial", 18), text_color="#1d2330", wraplength=820,
                         justify="left", anchor="w").pack(side="left", padx=14, pady=12, fill="x", expand=True)
            ctk.CTkButton(row, text="Voir sur le site", font=("Arial", 18, "bold"), height=44, fg_color="#236CFF",
                          command=lambda o=oid: self._open_order(o)).pack(side="right", padx=14)

    # --- gestes ------------------------------------------------------------------------

    def _clickable(self, widget, fn: Callable[[], None]) -> None:
        widget.bind("<Button-1>", lambda _e: fn())
        for child in widget.winfo_children():
            self._clickable(child, fn)

    def _scan_ticket(self, order: dict) -> None:
        self._say(f"Bip : ticket {order['id']}", "#236CFF")
        self.scan(f"Tk-{order['id']}")

    def _scan_article(self, art: dict, count: ctk.CTkLabel) -> None:
        if self.recording_order() != str(self.orders[self.index]["id"]):
            self._say("Clique d'abord sur le ticket.", "#f5a524")
            return
        if not art.get("scannable"):
            self._say("Pas de code-barres : regarde l'article, puis Valider.", "#f5a524")
            return
        n = self._counts[id(art)] = self._counts.get(id(art), 0) + 1
        count.configure(text=f"Bipé {n} fois")
        self.scan(art["ean"])

    def _action(self, name: str) -> None:
        if self.recording_order() != str(self.orders[self.index]["id"]):
            self._say("Clique d'abord sur le ticket.", "#f5a524")
            return
        self.action(name)

    def _next_order(self) -> None:
        if self.order_btn.cget("text") == "Recommencer":
            self.index, self.traces = 0, {}
            self._render()
        elif self.index < len(self.orders) - 1:
            self.index += 1
            self._render()
        else:
            self._recap()

    def _open_order(self, order_id: str) -> None:
        subprocess.Popen(["open", f"{self.site_url}/wp-admin/post.php?post={order_id}&action=edit"])

    # --- retours de TMO ---------------------------------------------------------------

    def on_verdict(self, order_id: str, title: str, tone: str, traced: bool, detail: str = "") -> None:
        hint = f" : {detail[0].lower()}{detail[1:]}" if detail and tone == "rouge" else ""
        self._say(title + hint, TONES.get(tone, "#3a404c"))
        if traced:
            self.traces.setdefault(str(order_id), []).append((title, tone))

    def on_message(self, text: str, tone: str) -> None:
        self._say(text, TONES.get(tone, "#3a404c"))

    def _say(self, text: str, color: str) -> None:
        try:
            dark = color in (TONES["vert"], TONES["ambre"])
            self.status.configure(text=text, fg_color=color, text_color="#111111" if dark else "#ffffff")
        except Exception:
            pass
