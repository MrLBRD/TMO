"""Contrôle des produits à la préparation (logique pure, sans Tk ni réseau).

Après le scan du ticket, TMO charge les articles de la commande (route WCBM
`wcbm/v1/tmo/orders/{id}/items`). Chaque scan produit est comparé aux EAN attendus ;
n'importe quel article peut aussi être validé à la main (touches du mini-clavier).
Le contrôle informe, il ne bloque jamais la vidéo ni l'impression.

Écrans : docs/design/scan-produit/maquette.html (A à H).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

_CODE_RE = re.compile(r"[0-9]{8,14}")


def normalize_ean(raw: object) -> str | None:
    """EAN-13 canonique, même règle que WCBM (`ProductCheck::normalize_ean`).

    8 à 14 chiffres (espaces tolérés), zéros de tête retirés puis complétés à 13 :
    l'UPC-A de 12 chiffres devient l'EAN-13 du même article. None sinon.
    """
    digits = re.sub(r"\s+", "", str(raw or ""))
    if not _CODE_RE.fullmatch(digits):
        return None
    core = digits.lstrip("0")
    if not core or len(core) > 13:  # GTIN-14 de carton : jamais sur l'article
        return None
    return core.zfill(13)


def is_product_code(raw: object) -> bool:
    """Un scan sans préfixe ticket qui a la forme d'un code d'article."""
    return normalize_ean(raw) is not None


@dataclass
class Line:
    line_id: int
    name: str
    size: str
    qty: int
    ean: str | None
    scannable: bool
    siblings: dict[str, str] = field(default_factory=dict)  # EAN → taille
    done: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.qty - self.done)

    @property
    def label(self) -> str:
        return f"{self.name} {self.size}".strip()


@dataclass(frozen=True)
class Verdict:
    kind: str  # prompt_scan, prompt_look, ok, more, not_in_order, wrong_size, already_done, manual, complete
    tone: str  # bleu, vert, rouge, ambre (couleurs de la maquette)
    title: str
    detail: str = ""
    line_id: int | None = None
    code: str = ""
    result: str | None = None  # verdict tracé (None : simple invite, rien à tracer)
    qty: int = 0  # pièces validées par ce geste

    @property
    def manual(self) -> bool:
        return self.result == "manual"

    def trace(self) -> dict[str, object]:
        return {"line_id": self.line_id or 0, "verdict": self.result, "code": self.code, "qty": self.qty}


@dataclass(frozen=True)
class Row:
    name: str
    size: str
    qty_text: str
    state: str  # done, current, todo


def lines_from_payload(payload: object) -> list[Line]:
    """Lignes de la réponse WCBM. ValueError si la réponse n'a pas la forme attendue."""
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        raise ValueError("réponse sans lignes")
    lines: list[Line] = []
    for raw in payload["lines"]:
        if not isinstance(raw, dict):
            raise ValueError("ligne illisible")
        try:
            line_id = int(raw["line_id"])
            qty = int(raw.get("qty", 0))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError("ligne illisible") from e
        if qty <= 0:
            continue
        ean = normalize_ean(raw.get("ean"))
        siblings: dict[str, str] = {}
        for sib in raw.get("siblings") or []:
            if isinstance(sib, dict) and (sib_ean := normalize_ean(sib.get("ean"))):
                siblings[sib_ean] = str(sib.get("size") or "")
        lines.append(
            Line(
                line_id=line_id,
                name=str(raw.get("name") or ""),
                size=str(raw.get("size") or ""),
                qty=qty,
                ean=ean,
                scannable=bool(raw.get("scannable")) and ean is not None,
                siblings=siblings,
            )
        )
    return lines


class OrderCheck:
    def __init__(self, order_id: str, lines: list[Line]) -> None:
        self.order_id = order_id
        self.lines = lines
        self.history: list[Verdict] = []  # gestes à tracer (scans et validations)
        self._current = self._next_todo(-1)

    # --- état ---------------------------------------------------------------

    @property
    def pieces_total(self) -> int:
        return sum(l.qty for l in self.lines)

    @property
    def pieces_done(self) -> int:
        return sum(min(l.done, l.qty) for l in self.lines)

    @property
    def complete(self) -> bool:
        return all(l.remaining == 0 for l in self.lines)

    @property
    def current_line(self) -> Line | None:
        return self.lines[self._current] if self._current is not None else None

    def rows(self) -> list[Row]:
        rows = []
        for i, l in enumerate(self.lines):
            state = "done" if l.remaining == 0 else ("current" if i == self._current else "todo")
            qty_text = f"{l.done}/{l.qty}" if 0 < l.done < l.qty else f"x{l.qty}"
            rows.append(Row(l.name, l.size, qty_text, state))
        return rows

    def prompt(self) -> Verdict:
        """Ce que l'écran demande quand aucun geste ne vient d'avoir lieu."""
        line = self.current_line
        if line is None:
            return Verdict("complete", "vert", "Tout est bon", "Imprime l'étiquette")
        if line.scannable:
            return Verdict("prompt_scan", "bleu", "Scanne un produit", line.label, line.line_id)
        title = f"Compte {line.remaining}" if line.remaining > 1 else "Même photo, même taille ?"
        return Verdict("prompt_look", "ambre", title, line.label, line.line_id)

    # --- gestes ---------------------------------------------------------------

    def scan(self, raw: object) -> Verdict:
        code = normalize_ean(raw)
        if code is None:
            return self._record(Verdict("not_in_order", "rouge", "Code illisible", str(raw or "")[:20], result="not_in_order"))

        matches = [i for i, l in enumerate(self.lines) if l.scannable and l.ean == code]
        todo = [i for i in matches if self.lines[i].remaining > 0]
        if todo:
            i = todo[0]
            line = self.lines[i]
            line.done += 1
            self._current = i if line.remaining else self._next_todo(i)
            if self.complete:
                return self._record(Verdict("complete", "vert", "Tout est bon", "Imprime l'étiquette", line.line_id, code, "ok", 1))
            if line.remaining:
                return self._record(Verdict("more", "vert", f"OK, encore {line.remaining}", line.label, line.line_id, code, "more", 1))
            return self._record(Verdict("ok", "vert", "OK", line.label, line.line_id, code, "ok", 1))
        if matches:
            line = self.lines[matches[0]]
            return self._record(Verdict("already_done", "ambre", "Déjà tout scanné", line.label, line.line_id, code, "already_done"))

        for i, l in enumerate(self.lines):
            if code in l.siblings:
                if l.remaining:
                    self._current = i
                return self._record(
                    Verdict("wrong_size", "rouge", f"Bon modèle, taille {l.siblings[code]}", f"Il faut du {l.size}", l.line_id, code, "wrong_size")
                )
        return self._record(Verdict("not_in_order", "rouge", "Pas dans cette commande", "Remets-le en rayon", None, code, "not_in_order"))

    def validate_current(self) -> Verdict:
        """Touche « Valider » : l'article en cours est bon, toute sa quantité restante."""
        line = self.current_line
        if line is None:
            return self.prompt()
        qty = line.remaining
        line.done = line.qty
        self._current = self._next_todo(self._current if self._current is not None else -1)
        if self.complete:
            return self._record(Verdict("complete", "vert", "Tout est bon", "Imprime l'étiquette", line.line_id, "", "manual", qty))
        return self._record(Verdict("manual", "vert", "Validé à la main", line.label, line.line_id, "", "manual", qty))

    def next_line(self) -> Verdict:
        """Touche « Suivant » : passe à l'article suivant encore à faire (en boucle)."""
        if self._current is None:
            return self.prompt()
        self._current = self._next_todo(self._current)
        return self.prompt()

    # --- interne ---------------------------------------------------------------

    def _next_todo(self, after: int) -> int | None:
        n = len(self.lines)
        for step in range(1, n + 1):
            i = (after + step) % n
            if self.lines[i].remaining > 0:
                return i
        return None

    def _record(self, verdict: Verdict) -> Verdict:
        self.history.append(verdict)
        return verdict
