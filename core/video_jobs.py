"""Vidéo de préparation à la demande : relève des demandes du site et envoi des vidéos.

Spec : wc-better-management, notes/specs/tmo-video-a-la-demande-2026-12-14.md (§2, §5 M7/M14/M15, §6).
- Relève au démarrage puis toutes les `poll_seconds` (120 s par défaut), seulement quand TMO tourne.
- Une requête à la fois, ≥ 1 s d'écart (site_link), arrêt du cycle à la première erreur,
  relève toutes les 15 min après 3 échecs de suite.
- Jamais de réencodage ni d'envoi pendant un enregistrement : arrêt immédiat, reprise 60 s après la fin.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

import cv2

from . import config as app_config

from .site_link import SiteError, SiteLink, clamp_poll_seconds
from .storage import _is_link, _subdirs, disk_free_bytes, project_root, sanitize_order_id

log = logging.getLogger(__name__)

ORDER_ID_RE = re.compile(r"[0-9]{5,10}")
TOKEN_RE = re.compile(r"[0-9a-f]{24}")
QUIET_AFTER_RECORDING_S = 60.0
FAILURES_BEFORE_BACKOFF = 3
BACKOFF_S = 15 * 60
MAX_REQUESTS_PER_POLL = 5
MAX_CHUNK_BYTES = 8 * 1024 * 1024
MAX_CHUNKS = 1024
OUT_FPS = 15
OUT_MAX_HEIGHT = 1080  # une caméra 1080p est envoyée en 1080p (2 Mbit/s), une 720p en 720p (1 Mbit/s)
# Vue demandée par le site (2 caméras) : les deux fichiers, ou une vidéo avec incrustation,
# caméra 1 ou 2 en grand. Absente (site ancien) : caméra 1 seule, comme avant.
VIEWS = ("both", "pip1", "pip2")
PIP_RATIO = 0.3  # largeur de la vidéo incrustée, en part de la grande
PIP_MARGIN = 16
FFMPEG_TIMEOUT_S = 30 * 60
STATE_KEEP_S = 7 * 24 * 3600
LOGS_MAX_BYTES = 5 * 1024 * 1024
LOG_NAMES = ("tmo.log", "tmo.log.1", "tmo.log.2", "tmo.log.3")
SENSITIVE_KEY_RE = re.compile(r"key|secret|token|password|passwd|signature|authorization|protected", re.I)
# Même règle que le site (§11.4) : après le mot et « : » ou « = », tout jusqu'à la fin de la ligne.
SENSITIVE_LINE_RE = re.compile(
    r"(?i)(x-tmo-key|video_key\w*|secret|api_key|password|passwd|token|signature|authorization)\s*[:=][^\n]*"
)


class Interrupted(Exception):
    """Un enregistrement a démarré : le travail vidéo s'arrête tout de suite."""


# ---------------------------------------------------------------------------
# Fichiers de la commande
# ---------------------------------------------------------------------------

def find_order_videos(output_dir: Path, order_id: str) -> list[Path]:
    """`{ID}.mp4` et `{ID}_N.mp4` de tous les jours `output/AAAA/MM/JJ/`, du plus ancien au plus récent.

    `order_id` venu du site : 5 à 10 chiffres ASCII exactement, sinon rien. Ni lien ni jonction suivis,
    chemin résolu obligatoirement sous `output_dir`.
    """
    oid = str(order_id)
    if not ORDER_ID_RE.fullmatch(oid) or sanitize_order_id(oid) != oid:
        return []
    try:
        root = output_dir.resolve(strict=True)
    except OSError:
        return []
    name_re = re.compile(rf"{oid}(?:_([0-9]{{1,4}}))?\.mp4")
    found: list[tuple[tuple[str, str, str, int], Path]] = []
    for year in _subdirs(output_dir, r"\d{4}"):
        for month in _subdirs(year, r"\d{2}"):
            for day in _subdirs(month, r"\d{2}"):
                try:
                    entries = list(day.iterdir())
                except OSError:
                    continue
                for path in entries:
                    m = name_re.fullmatch(path.name)
                    if not m or _is_link(path) or not path.is_file():
                        continue
                    try:
                        if not path.resolve(strict=True).is_relative_to(root):
                            continue
                    except OSError:
                        continue
                    found.append(((year.name, month.name, day.name, int(m.group(1) or 0)), path))
    return [p for _, p in sorted(found)]


def find_twin(output_dir: Path, main: Path) -> Path | None:
    """Fichier de la 2e caméra filmé avec `main` (`123456_1.mp4` → `123456_1-cam2.mp4`), sinon None."""
    twin = main.with_name(main.stem + "-cam2.mp4")
    try:
        if _is_link(twin) or not twin.is_file() or not twin.resolve(strict=True).is_relative_to(output_dir.resolve(strict=True)):
            return None
    except OSError:
        return None
    return twin


# ---------------------------------------------------------------------------
# Incrustation (vue « une grande, une petite »)
# ---------------------------------------------------------------------------

def compose_pip(big: Path, small: Path, dst: Path, should_stop: Callable[[], bool]) -> bool:
    """Une vidéo : `big` en plein cadre, `small` incrustée en haut à droite (mp4v, 15 i/s).

    Les deux fichiers commencent au même instant (enregistreur) : l'image de chacun est prise à
    la même heure. Si la petite s'arrête avant (caméra débranchée), l'incrustation disparaît ; si
    la grande s'arrête avant, la petite passe en plein cadre jusqu'au bout.
    """
    caps = [cv2.VideoCapture(str(big)), cv2.VideoCapture(str(small))]
    writer = None
    i = 0
    try:
        if not all(c.isOpened() for c in caps):
            return False
        fps = [float(c.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0 for c in caps]
        size = _out_size(int(caps[0].get(cv2.CAP_PROP_FRAME_WIDTH)), int(caps[0].get(cv2.CAP_PROP_FRAME_HEIGHT)))
        if size[0] <= 0 or size[1] <= 0:
            return False
        writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"), OUT_FPS, size)
        if not writer.isOpened():
            return False
        frames: list[Any] = [None, None]
        read = [0, 0]
        alive = [True, True]
        while True:
            if i % 15 == 0 and should_stop():
                raise Interrupted()
            for k in (0, 1):
                need = int(i / OUT_FPS * fps[k])  # image de cette caméra à la même heure
                while alive[k] and read[k] <= need:
                    ok, frame = caps[k].read()
                    if ok:
                        frames[k] = frame
                        read[k] += 1
                    else:
                        alive[k], frames[k] = False, None
            if not any(alive):
                break
            base, inset = (frames[0], frames[1]) if alive[0] else (frames[1], None)
            if (base.shape[1], base.shape[0]) != size:
                out = cv2.resize(base, size, interpolation=cv2.INTER_AREA)
            else:
                out = base.copy()
            if inset is not None:
                w = int(size[0] * PIP_RATIO) // 2 * 2
                h = int(w * inset.shape[0] / inset.shape[1]) // 2 * 2
                x, y = size[0] - w - PIP_MARGIN, PIP_MARGIN
                out[y:y + h, x:x + w] = cv2.resize(inset, (w, h), interpolation=cv2.INTER_AREA)
                cv2.rectangle(out, (x - 1, y - 1), (x + w, y + h), (255, 255, 255), 2)
            writer.write(out)
            i += 1
    finally:
        for c in caps:
            c.release()
        if writer is not None:
            writer.release()
    return i > 0 and dst.exists() and dst.stat().st_size > 0


# ---------------------------------------------------------------------------
# Réencodage H.264
# ---------------------------------------------------------------------------

@dataclass
class PreparedVideo:
    path: Path
    codec: str  # "h264" ou "mp4v" (envoyé tel quel, faute d'encodeur)
    width: int
    height: int
    duration_s: int
    encode_s: float
    temporary: bool


def _out_size(width: int, height: int) -> tuple[int, int]:
    if height <= OUT_MAX_HEIGHT:
        return width - width % 2, height - height % 2
    w = int(round(width * OUT_MAX_HEIGHT / height / 2)) * 2
    return w, OUT_MAX_HEIGHT


def probe_video(src: Path) -> tuple[int, int, float, int]:
    cap = cv2.VideoCapture(str(src))
    try:
        return (
            int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0),
            int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0),
            float(cap.get(cv2.CAP_PROP_FPS) or 0.0),
            int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0),
        )
    finally:
        cap.release()


def encode_opencv(
    src: Path, dst: Path, should_stop: Callable[[], bool], api: int, fourcc: str = "H264"
) -> bool:
    """Relit le mp4v et le réécrit (1080p max, 15 i/s). `api` = cv2.CAP_MSMF sous Windows (Media Foundation)."""
    cap = cv2.VideoCapture(str(src))
    writer = None
    try:
        if not cap.isOpened():
            return False
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0
        size = _out_size(int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        if size[0] <= 0 or size[1] <= 0:
            return False
        writer = cv2.VideoWriter(str(dst), api, cv2.VideoWriter_fourcc(*fourcc), OUT_FPS, size)
        if not writer.isOpened():
            return False
        step = max(1.0, fps / OUT_FPS)
        next_keep = 0.0
        index = written = 0
        while True:
            if index % 15 == 0 and should_stop():
                raise Interrupted()
            ok, frame = cap.read()
            if not ok:
                break
            if index >= next_keep:
                if (frame.shape[1], frame.shape[0]) != size:
                    frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
                writer.write(frame)
                written += 1
                next_keep += step
            index += 1
    finally:
        cap.release()
        if writer is not None:
            writer.release()
    return written > 0 and dst.exists() and dst.stat().st_size > 0


def find_ffmpeg() -> str | None:
    bundled = project_root() / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return str(bundled) if bundled.is_file() else shutil.which("ffmpeg")


def encode_ffmpeg(src: Path, dst: Path, should_stop: Callable[[], bool]) -> bool:
    exe = find_ffmpeg()
    if not exe:
        return False
    height = _out_size(*probe_video(src)[:2])[1]
    cmd = [
        exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-an",
        "-c:v", "libopenh264", "-b:v", "2M" if height > 720 else "1M", "-r", str(OUT_FPS), "-vf", f"scale=-2:{height}",
        "-movflags", "+faststart", str(dst),
    ]
    flags = 0x00004000 | 0x08000000 if os.name == "nt" else 0  # BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    deadline = time.monotonic() + FFMPEG_TIMEOUT_S
    try:
        while proc.poll() is None:
            if should_stop():
                raise Interrupted()
            if time.monotonic() > deadline:
                return False
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def default_encoders() -> list[Callable[[Path, Path, Callable[[], bool]], bool]]:
    encoders: list[Callable[[Path, Path, Callable[[], bool]], bool]] = []
    if os.name == "nt":
        encoders.append(lambda s, d, stop: encode_opencv(s, d, stop, api=cv2.CAP_MSMF))
    encoders.append(encode_ffmpeg)
    return encoders


def prepare_video(
    src: Path,
    work_dir: Path,
    should_stop: Callable[[], bool],
    encoders: list[Callable[[Path, Path, Callable[[], bool]], bool]] | None = None,
) -> PreparedVideo:
    """H.264 par le premier encodeur qui marche ; sinon l'original mp4v (jamais modifié)."""
    started = time.monotonic()
    width, height, fps, frames = probe_video(src)
    duration = int(round(frames / fps)) if fps > 0 else 0
    work_dir.mkdir(parents=True, exist_ok=True)
    for encoder in default_encoders() if encoders is None else encoders:
        dst = work_dir / f"{src.stem}-{secrets.token_hex(4)}.mp4"
        try:
            if encoder(src, dst, should_stop):
                w, h = _out_size(width, height)
                return PreparedVideo(dst, "h264", w, h, duration, time.monotonic() - started, True)
        except Interrupted:
            dst.unlink(missing_ok=True)
            raise
        except Exception as e:
            log.warning("prep_video_encoder_failed source=%s error=%s", src.name, e)
        dst.unlink(missing_ok=True)
    log.warning("prep_video_no_h264 source=%s : envoi en mp4v", src.name)
    return PreparedVideo(src, "mp4v", width, height, duration, time.monotonic() - started, False)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Relève et envoi
# ---------------------------------------------------------------------------

def parse_poll(data: dict[str, Any]) -> tuple[list[tuple[str, str, str]], dict[str, set[int]]]:
    """Demandes valides (au plus 5, avec leur vue, "" si aucune) et morceaux déjà reçus par video_id."""
    requests_out: list[tuple[str, str, str]] = []
    resume: dict[str, set[int]] = {}
    raw = data.get("requests")
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        rid, oid = str(item.get("request_id", "")), str(item.get("order_id", ""))
        if not TOKEN_RE.fullmatch(rid) or not ORDER_ID_RE.fullmatch(oid):
            log.warning("prep_video_bad_request_ignored")
            continue
        view = item.get("view")
        if len(requests_out) < MAX_REQUESTS_PER_POLL:
            requests_out.append((rid, oid, view if view in VIEWS else ""))
        for r in item.get("resume") or []:
            if isinstance(r, dict) and TOKEN_RE.fullmatch(str(r.get("video_id", ""))):
                chunks = r.get("received_chunks") or []
                resume[str(r["video_id"])] = {
                    int(n) for n in chunks if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < MAX_CHUNKS
                }
    return requests_out, resume


class VideoJobs:
    """Thread de fond unique. `notify(niveau, texte)` alimente le voyant (niveau : ok, info, warn, error)."""

    def __init__(
        self,
        link_factory: Callable[[], SiteLink | None],
        output_dir: Callable[[], Path],
        app_version: str,
        state_path: Path,
        work_dir: Path,
        notify: Callable[[str, str], None],
        encoders: list[Callable[[Path, Path, Callable[[], bool]], bool]] | None = None,
        cameras: Callable[[], int] = lambda: 1,
    ) -> None:
        self._cameras = cameras
        self._link_factory = link_factory
        self._output_dir = output_dir
        self._app_version = app_version
        self._state_path = state_path
        self._work_dir = work_dir
        self._notify = notify
        self._encoders = encoders
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._recording = False
        self._recording_ended = -math.inf
        self.clock: Callable[[], float] = time.monotonic
        self.poll_seconds = 120
        self.failures = 0
        self.revoked = False
        self.paused = False

    # -- pilotage (thread UI) ------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._cleanup_work_dir()
            self._thread = threading.Thread(target=self._run, name="tmo_video_jobs", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def reset(self) -> None:
        """Après une association ou un changement de réglages : relève tout de suite."""
        self.revoked = False
        self.failures = 0
        self._wake.set()

    def notify_recording(self, active: bool) -> None:
        self._recording = active
        if not active:
            self._recording_ended = self.clock()

    def busy(self) -> bool:
        return self._recording or self.clock() - self._recording_ended < QUIET_AFTER_RECORDING_S

    # -- boucle ---------------------------------------------------------------

    def _run(self) -> None:
        _lower_thread_priority()
        while not self._stop.is_set():
            self.run_once()
            self._wake.clear()
            self._wake.wait(self.next_delay())

    def next_delay(self) -> float:
        if self.revoked:
            return 24 * 3600
        if self.failures >= FAILURES_BEFORE_BACKOFF:
            return BACKOFF_S
        if self.paused:  # reprise dès la fin du délai de 60 s après l'enregistrement
            return min(self.poll_seconds, QUIET_AFTER_RECORDING_S + 1)
        return self.poll_seconds

    def run_once(self) -> None:
        if self.revoked:
            return
        self.paused = False
        try:
            self._cycle()
            self.failures = 0
        except Interrupted:
            self.paused = True
            self._notify("info", "Vidéo : envoi en pause pendant la préparation")
        except SiteError as e:
            self._on_error(e)
        except Exception as e:  # jamais de plantage du thread, l'enregistreur n'est pas concerné
            log.exception("prep_video_cycle_failed")
            self._on_error(SiteError("internal", str(e)))

    def _on_error(self, e: SiteError) -> None:
        log.warning("prep_video_error kind=%s status=%s code=%s", e.kind, e.status, e.code)
        if e.status == 403:
            self.revoked = True
            self._notify("error", "Vidéo : poste dissocié du site")
            return
        if e.kind == "config":  # réglage local (URL, clé) : rien n'est parti vers le site
            self._notify("warn", f"Vidéo : {e}")
            return
        self.failures += 1
        if e.status == 401 and e.server_time is not None and _clock_skewed(e.server_time):
            self._notify("warn", "Vidéo : horloge du PC décalée")
        elif self.failures >= FAILURES_BEFORE_BACKOFF:
            self._notify("error", "Vidéo : site injoignable")

    def _cycle(self) -> None:
        link = self._link_factory()
        if link is None:
            self._notify("info", "Vidéo : poste non associé")
            return
        free = disk_free_bytes(self._output_dir())
        data = link.post_json(
            "/poll",
            {
                "app_version": self._app_version,
                "recording": self.busy(),
                "free_disk_mb": int(free // (1024 * 1024)) if free is not None else None,
                "cameras": self._cameras(),  # 2 : le site propose de choisir la vue
            },
        )
        self.poll_seconds = clamp_poll_seconds(data.get("poll_seconds"))
        pending, resume = parse_poll(data)
        logs_requested = data.get("logs_requested") is True
        if not pending and not logs_requested:
            return
        for request_id, order_id, view in pending:
            self._process(link, request_id, order_id, resume, view)
        if logs_requested:
            self._check()
            link.post_bytes_gzip_json("/logs", build_logs_payload(app_config.log_path(), app_config.config_path()))
            log.info("prep_video_logs_sent")

    def _check(self) -> None:
        if self._stop.is_set() or self.busy():
            raise Interrupted()

    def _process(
        self, link: SiteLink, request_id: str, order_id: str, resume: dict[str, set[int]], view: str = ""
    ) -> None:
        state = self._load_state()
        done: list[str] = state["done"].setdefault(request_id, {"names": [], "at": time.time()})["names"]
        found = 0
        output_dir = self._output_dir()
        try:
            for src in find_order_videos(output_dir, order_id):
                twin = find_twin(output_dir, src) if view else None
                # (nom envoyé au site, fichier en grand, fichier incrusté)
                items: list[tuple[str, Path, Path | None]] = [(src.name, src, None)]
                if twin is not None and view == "both":
                    items.append((twin.name, twin, None))
                elif twin is not None:
                    big, small = (src, twin) if view == "pip1" else (twin, src)
                    items = [(f"{src.stem}-{view}.mp4", big, small)]
                for name, path, inset in items:
                    self._check()
                    if name not in done:
                        self._send_video(link, state, request_id, order_id, path, resume, name, inset, src)
                        done.append(name)
                        self._save_state(state)
                    found += 1
        except SiteError as e:
            if e.signed and e.status in (400, 409, 413, 422, 507):
                try:
                    link.post_json(
                        f"/requests/{request_id}/result",
                        {"found": found, "error": f"{e.code or 'erreur'} (HTTP {e.status})"},
                    )
                except SiteError:
                    pass
            raise
        self._check()
        try:
            link.post_json(f"/requests/{request_id}/result", {"found": found})
        except SiteError as e:
            # Demande déjà close, ou ce poste a déjà répondu (§11.3) : rien à refaire.
            if not (e.signed and e.code == "request_closed"):
                raise
        state["done"].pop(request_id, None)
        self._save_state(state)
        if found:
            self._notify("ok", f"Vidéo envoyée : commande {order_id}")

    def _send_video(
        self,
        link: SiteLink,
        state: dict[str, Any],
        request_id: str,
        order_id: str,
        src: Path,
        resume: dict[str, set[int]],
        source_name: str | None = None,
        inset: Path | None = None,
        main: Path | None = None,
    ) -> None:
        """`src` envoyé sous `source_name` ; avec `inset`, d'abord composé (src en grand, inset en petit).
        `main` : fichier de la 1re caméra, dont l'heure date l'enregistrement."""
        source_name = source_name or src.name
        main = main or src
        videos: dict[str, dict[str, Any]] = state["videos"]
        entry_id = next(
            (
                vid for vid, v in videos.items()
                if v.get("request_id") == request_id and v.get("source") == source_name
                and vid in resume and Path(v.get("file", "")).is_file()
            ),
            None,
        )
        started = time.monotonic()
        if entry_id is not None:
            entry = videos[entry_id]
            received = resume[entry_id]
        else:
            prepared = self._prepare(src, inset)
            try:
                self._check()
                size = prepared.path.stat().st_size
                sha = file_sha256(prepared.path)
                st = main.stat()
                init = link.post_json(
                    f"/requests/{request_id}/videos",
                    {
                        "source_name": source_name,
                        "recorded_at": datetime.fromtimestamp(st.st_mtime - prepared.duration_s).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                        "bytes": size,
                        "sha256": sha,
                        "duration_s": prepared.duration_s,
                        "codec": prepared.codec,
                        "width": prepared.width,
                        "height": prepared.height,
                    },
                )
            except BaseException:
                if prepared.temporary:
                    prepared.path.unlink(missing_ok=True)
                raise
            entry = {
                "request_id": request_id,
                "source": source_name,
                "file": str(prepared.path),
                "temporary": prepared.temporary,
                "bytes": size,
                "raw_bytes": st.st_size,
                "codec": prepared.codec,
                "duration_s": prepared.duration_s,
                "encode_s": round(prepared.encode_s, 1),
            }
            if init.get("already_have") is True:
                self._log_sent(order_id, entry, 0.0, "already_have")
                self._discard(entry)
                return
            entry_id = str(init.get("video_id", ""))
            chunk_bytes = init.get("chunk_bytes")
            if (
                not TOKEN_RE.fullmatch(entry_id)
                or not isinstance(chunk_bytes, int)
                or not 0 < chunk_bytes <= MAX_CHUNK_BYTES
            ):
                self._discard(entry)
                raise SiteError("http", "réponse d'initialisation invalide")
            entry["chunk_bytes"] = chunk_bytes
            videos[entry_id] = entry
            self._save_state(state)
            received = set()

        path = Path(entry["file"])
        chunk_bytes = int(entry["chunk_bytes"])
        count = max(1, math.ceil(int(entry["bytes"]) / chunk_bytes))
        with path.open("rb") as f:
            for n in range(count):
                if n in received:
                    continue
                self._check()
                f.seek(n * chunk_bytes)
                resp = link.post_bytes(f"/videos/{entry_id}/chunks/{n}", f.read(chunk_bytes))
                if resp.get("received") != n:
                    raise SiteError("http", "accusé de morceau incohérent")
        self._check()
        try:
            link.post_json(f"/videos/{entry_id}/complete", {})
        except SiteError as e:
            if e.signed and e.code in ("file_hash_mismatch", "not_mp4"):  # fichier effacé par le site : init à refaire
                videos.pop(entry_id, None)
                self._discard(entry)
                self._save_state(state)
            raise
        videos.pop(entry_id, None)
        self._save_state(state)
        self._log_sent(order_id, entry, time.monotonic() - started, "sent")
        self._discard(entry)

    def _prepare(self, src: Path, inset: Path | None) -> PreparedVideo:
        if inset is None:
            return prepare_video(src, self._work_dir, self.busy, self._encoders)
        self._work_dir.mkdir(parents=True, exist_ok=True)
        composed = self._work_dir / f"{src.stem}-pip-{secrets.token_hex(4)}.mp4"
        try:
            if not compose_pip(src, inset, composed, self.busy):
                log.warning("prep_video_pip_failed source=%s : caméra en grand seule", src.name)
                composed.unlink(missing_ok=True)
                return prepare_video(src, self._work_dir, self.busy, self._encoders)
            prepared = prepare_video(composed, self._work_dir, self.busy, self._encoders)
        except BaseException:
            composed.unlink(missing_ok=True)
            raise
        if prepared.path == composed:
            prepared.temporary = True  # pas d'encodeur H.264 : la composition mp4v part telle quelle
        else:
            composed.unlink(missing_ok=True)
        return prepared

    def _log_sent(self, order_id: str, entry: dict[str, Any], upload_s: float, outcome: str) -> None:
        # Remplace la mesure du lot 0 : taille brute, taille envoyée, durée, temps de réencodage.
        log.info(
            "prep_video_%s order_id=%s source=%s codec=%s raw_bytes=%s sent_bytes=%s duration_s=%s encode_s=%s upload_s=%.1f",
            outcome, order_id, entry["source"], entry["codec"], entry["raw_bytes"], entry["bytes"],
            entry["duration_s"], entry["encode_s"], upload_s,
        )

    def _discard(self, entry: dict[str, Any]) -> None:
        if entry.get("temporary"):
            Path(entry["file"]).unlink(missing_ok=True)

    # -- état local (reprise après coupure) -----------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError
        except (OSError, ValueError):
            state = {}
        state.setdefault("videos", {})
        state.setdefault("done", {})
        cutoff = time.time() - STATE_KEEP_S
        state["done"] = {k: v for k, v in state["done"].items() if isinstance(v, dict) and v.get("at", 0) > cutoff}
        return state

    def _save_state(self, state: dict[str, Any]) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError as e:
            log.warning("prep_video_state_save_failed error=%s", e)

    def _cleanup_work_dir(self) -> None:
        """Fichiers réencodés orphelins (envoi abandonné) : effacés au démarrage."""
        keep = {v.get("file") for v in self._load_state()["videos"].values()}
        try:
            for p in self._work_dir.glob("*.mp4"):
                if str(p) not in keep:
                    p.unlink(missing_ok=True)
        except OSError:
            pass


def redact_config(data: Any) -> Any:
    """config.json sans aucune valeur dont la clé évoque un secret (même liste que le site)."""
    if isinstance(data, dict):
        return {k: redact_config(v) for k, v in data.items() if not SENSITIVE_KEY_RE.search(str(k))}
    if isinstance(data, list):
        return [redact_config(v) for v in data]
    return data


def build_logs_payload(log_file: Path, config_file: Path, limit: int = LOGS_MAX_BYTES) -> dict[str, Any]:
    """Fin de tmo.log et de ses rotations + config.json expurgé, JSON ≤ `limit` octets."""
    files: list[dict[str, str]] = []
    for name in LOG_NAMES:
        path = log_file.with_name(name)
        try:
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - limit))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        files.append({"name": name, "content": SENSITIVE_LINE_RE.sub(r"\1=***", text.replace("\x00", ""))})
    try:
        cfg = redact_config(json.loads(config_file.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        cfg = {}
    payload = {"files": files, "config": cfg if isinstance(cfg, dict) else {}}
    while len(json.dumps(payload, ensure_ascii=False).encode()) > limit:
        if len(files) > 1:
            files.pop()  # la rotation la plus ancienne part d'abord
        elif files and files[0]["content"]:
            files[0]["content"] = files[0]["content"][len(files[0]["content"]) // 2 :]
        else:
            break
    return payload


def _clock_skewed(server_time: int) -> bool:
    server_s = server_time / 1000 if server_time > 10**11 else server_time  # secondes ou millisecondes
    return abs(server_s - time.time()) > 300


def _lower_thread_priority() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.SetThreadPriority(k32.GetCurrentThread(), -2)  # THREAD_PRIORITY_LOWEST
    except Exception:
        pass
