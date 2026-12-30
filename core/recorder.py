from __future__ import annotations

from collections import deque
from collections.abc import Callable
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import logging
import math
import os
import queue
import threading
import time
import uuid

import cv2
import numpy as np

log = logging.getLogger(__name__)


def simulation_mode() -> bool:
    """Simulateur sur Mac (`TMO_SIMULATION=1`, variable d'environnement seulement) : caméra simulée."""
    return os.environ.get("TMO_SIMULATION") == "1"


class SimulatedCamera:
    """Remplace cv2.VideoCapture en simulation : image fixe « SIMULATION » à 30 i/s, rien n'est filmé."""

    WIDTH, HEIGHT, FPS = 1280, 720, 30.0

    def __init__(self) -> None:
        self._frame = np.full((self.HEIGHT, self.WIDTH, 3), 40, dtype=np.uint8)
        cv2.putText(self._frame, "SIMULATION", (380, 380), cv2.FONT_HERSHEY_SIMPLEX, 3, (200, 200, 200), 6)

    def isOpened(self) -> bool:  # noqa: N802 (nom de l'API OpenCV)
        return True

    def read(self) -> tuple[bool, np.ndarray]:
        time.sleep(1 / self.FPS)
        return True, self._frame.copy()

    def get(self, prop: int) -> float:
        return {cv2.CAP_PROP_FRAME_WIDTH: self.WIDTH, cv2.CAP_PROP_FRAME_HEIGHT: self.HEIGHT, cv2.CAP_PROP_FPS: self.FPS}.get(prop, 0.0)

    def set(self, prop: int, value: float) -> bool:
        return False

    def release(self) -> None:
        pass

try:
    from pyzbar.pyzbar import decode as zbar_decode
    from pyzbar.pyzbar import ZBarSymbol
except Exception:
    zbar_decode = None
    ZBarSymbol = None

# zbar (donc pyzbar) ne sait pas décoder le Data Matrix — pylibdmtx (libdmtx)
# est utilisé en complément, en parallèle du backend QR choisi ci-dessous.
try:
    from pylibdmtx.pylibdmtx import decode as dmtx_decode
except Exception:
    dmtx_decode = None

from .storage import (
    build_video_path,
    default_output_dir,
    ensure_dir,
    is_valid_order_id,
    parse_qr_value,
    sanitize_order_id,
)

TAIL_S = 1.0  # seconde retirée en fin de fichier quand le scan suivant arrête l'enregistrement
_QR_ERROR_THRESHOLD = 10  # Consecutive decode exceptions before disabling QR/Data Matrix
_DMTX_TIMEOUT_MS = 50  # Réduit du défaut (souvent 200ms+) pour ne pas throttler le thread de capture
RETRY_S = 5.0  # caméra perdue ou dossier vidéo inaccessible : nouvel essai toutes les 5 s
READ_FAIL_S = 1.0  # lectures ratées de suite avant de fermer la caméra 1 (un raté isolé ne coupe rien)
STALE_S = 2.0  # sans image depuis ce délai, la caméra 1 est annoncée débranchée


@dataclass(frozen=True)
class RecorderEvent:
    type: str
    order_id: str | None = None
    carrier_code: str | None = None
    message: str | None = None
    timestamp: float = field(default_factory=time.time)


def list_cameras(
    max_index: int = 10, skip: "set[int] | frozenset[int]" = frozenset()
) -> list[tuple[int, int | None, int | None]]:
    """Sonde les index caméra 0..max_index en les ouvrant brièvement.

    `skip` (les index déjà ouverts : caméra 1, caméra 2, aperçu) est exclu de la
    sonde : le rouvrir via DirectShow/MSMF pendant qu'un autre handle du même
    périphérique est déjà ouvert casse le flux de capture en cours (constaté :
    ouvrir les Paramètres coupait la caméra jusqu'au redémarrage de l'app).
    """
    found: list[tuple[int, int | None, int | None]] = []
    prev_log_level: int | None = None
    used_log_api: str | None = None
    try:
        log_api = getattr(getattr(cv2, "utils", None), "logging", None)
        if log_api is not None and hasattr(log_api, "setLogLevel"):
            if hasattr(log_api, "getLogLevel"):
                prev_log_level = int(log_api.getLogLevel())
            silent = int(getattr(log_api, "LOG_LEVEL_SILENT", 0))
            log_api.setLogLevel(silent)
            used_log_api = "utils"
        elif hasattr(cv2, "setLogLevel"):
            if hasattr(cv2, "getLogLevel"):
                prev_log_level = int(cv2.getLogLevel())
            cv2.setLogLevel(0)
            used_log_api = "cv2"
    except Exception:
        prev_log_level = None
        used_log_api = None

    try:
        for idx in range(max_index + 1):
            if idx in skip:
                found.append((idx, None, None))
                continue

            cap: cv2.VideoCapture | None
            if os.name == "nt":
                cap = None
                for api in (cv2.CAP_DSHOW, cv2.CAP_MSMF):
                    probe = cv2.VideoCapture(idx, api)
                    if probe.isOpened():
                        cap = probe
                        break
                    try:
                        probe.release()
                    except Exception:
                        pass
                if cap is None:
                    probe = cv2.VideoCapture(idx)
                    if probe.isOpened():
                        cap = probe
                    else:
                        try:
                            probe.release()
                        except Exception:
                            pass
                        continue
            else:
                cap = cv2.VideoCapture(idx)
                if not cap.isOpened():
                    try:
                        cap.release()
                    except Exception:
                        pass
                    continue

            width: int | None = None
            height: int | None = None
            try:
                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                if w > 0 and h > 0:
                    width, height = w, h
                else:
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        fh, fw = frame.shape[:2]
                        width, height = int(fw), int(fh)
            except Exception:
                pass
            finally:
                try:
                    cap.release()
                except Exception:
                    pass

            found.append((idx, width, height))
    finally:
        if prev_log_level is not None:
            try:
                if used_log_api == "utils":
                    cv2.utils.logging.setLogLevel(prev_log_level)
                elif used_log_api == "cv2":
                    cv2.setLogLevel(prev_log_level)
            except Exception:
                pass

    return found


SIZES = {720: (1280, 720), 1080: (1920, 1080)}


def open_camera(index: int) -> "cv2.VideoCapture | SimulatedCamera | None":
    """Ouvre la caméra (DirectShow puis Media Foundation sous Windows), MJPEG, tampon d'une image."""
    if simulation_mode():
        return SimulatedCamera()
    if os.name == "nt":
        cap = None
        for api in (cv2.CAP_DSHOW, cv2.CAP_MSMF, None):
            probe = cv2.VideoCapture(index) if api is None else cv2.VideoCapture(index, api)
            if probe.isOpened():
                cap = probe
                break
            try:
                probe.release()
            except Exception:
                pass
    else:
        cap = cv2.VideoCapture(index)
    if cap is None or not cap.isOpened():
        if cap is not None:
            cap.release()
        return None
    for prop, value in (
        (cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG")),  # 30 i/s en HD, et bande passante USB réduite (2 caméras)
        (cv2.CAP_PROP_BUFFERSIZE, 1),  # toujours l'image la plus fraîche
    ):
        try:
            cap.set(prop, value)
        except Exception:
            pass
    return cap


def camera_count() -> int:
    """Caméras branchées (Windows). 0 : aucune, ou inconnu."""
    if os.name != "nt":
        return 0
    try:
        cfgmgr = ctypes.windll.cfgmgr32
        category = ctypes.create_string_buffer(
            uuid.UUID("E5323777-F976-4F5B-9B55-B94699C46E44").bytes_le, 16  # KSCATEGORY_VIDEO_CAMERA
        )
        size = ctypes.c_ulong()
        code = cfgmgr.CM_Get_Device_Interface_List_SizeW(ctypes.byref(size), category, None, 0)
        if code == 0:
            paths = ctypes.create_unicode_buffer(size.value)
            code = cfgmgr.CM_Get_Device_Interface_ListW(category, None, paths, size, 0)
        if code != 0:
            raise OSError(f"cfgmgr32 code {code}")
        return sum(1 for path in paths[:].split("\0") if path)
    except Exception as e:
        log.warning("camera_count_failed error=%s", e)
        return 0


def reopen_camera(index: int, seen: int) -> "cv2.VideoCapture | SimulatedCamera | None":
    """Rouvre une caméra perdue. `seen` : caméras branchées à sa dernière ouverture (0 : jamais ouverte).

    Tant qu'il en manque une, Windows décale les numéros : `index` désignerait l'autre caméra,
    celle qui filme encore, et l'ouvrir ici couperait son image.
    shortcut: une autre caméra retirée pour de bon bloque la réouverture jusqu'au redémarrage de TMO.
    """
    return None if 0 < camera_count() < seen else open_camera(index)


def _set_size(cap: object, height: int) -> tuple[int, int]:
    width, height = SIZES[height]
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)  # type: ignore[attr-defined]
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)  # type: ignore[attr-defined]
    except Exception:
        pass
    if os.name == "nt":  # images noires pendant l'initialisation
        for _ in range(5):
            cap.read()  # type: ignore[attr-defined]
    ok, frame = cap.read()  # type: ignore[attr-defined]
    if ok and frame is not None:
        return int(frame.shape[1]), int(frame.shape[0])
    return width, height


def _measure_fps(cap: object, frames: int = 12, limit_s: float = 0.8) -> float:
    start = time.time()
    n = 0
    while n < frames and time.time() - start < limit_s:
        ok, _ = cap.read()  # type: ignore[attr-defined]
        if not ok:
            break
        n += 1
    span = time.time() - start
    return n / span if span > 0 and n > 1 else 0.0


def choose_resolution(cap: object, pref: int) -> tuple[tuple[int, int], bool | None]:
    """Taille d'image de la caméra et « tient le 1080p ? » (None : pas essayé).

    `pref` 720 ou 1080 : imposé (la caméra peut l'ignorer). 0 = auto : 1080p si la caméra le donne
    à 25 i/s au moins ; sinon 720p, sauf si le 720p n'est pas plus rapide (c'est alors la lumière
    qui limite le débit, pas la caméra).
    """
    if pref == 720:
        return _set_size(cap, 720), None
    size = _set_size(cap, 1080)
    holds = size[1] >= 1080
    if pref == 1080 or not holds:
        return (size if holds or pref == 1080 else _set_size(cap, 720)), holds
    fps_1080 = _measure_fps(cap)
    if fps_1080 >= 25:
        return size, True
    size_720 = _set_size(cap, 720)
    if _measure_fps(cap) >= 1.3 * max(fps_1080, 1.0):
        return size_720, False
    return _set_size(cap, 1080), True


def _offer(q: "queue.Queue[tuple[np.ndarray, float] | None]", item: tuple[np.ndarray, float]) -> None:
    """Dépose une image pour l'écriture ; file pleine : la plus ancienne part."""
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
            q.put_nowait(item)
        except (queue.Empty, queue.Full):
            return


def camera2_path(main_path: Path) -> Path:
    """Fichier de la 2e caméra, à côté de celui de la 1re : 123456_1.mp4 → 123456_1-cam2.mp4."""
    return main_path.with_name(main_path.stem + "-cam2.mp4")


class SecondCamera:
    """2e caméra (vue d'ensemble) : filme seulement, jamais de lecture de QR.

    Son thread est à part : débranchée, elle ne touche ni la caméra principale ni son
    enregistrement ; elle prévient (`camera2` lost/back) et se rouvre toute seule.
    """

    def __init__(self, index: int, events: "queue.Queue[RecorderEvent]", height_pref: int = 0) -> None:
        self.index = index
        self.events = events
        self._height_pref = height_pref
        self.resolution: tuple[int, int] | None = None
        self.supports_1080: bool | None = None
        self.ok = False
        self._warned = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._latest: np.ndarray | None = None
        self._frame_times: deque[float] = deque(maxlen=90)
        self._queue: queue.Queue[tuple[np.ndarray, float] | None] | None = None
        self._writer_thread: threading.Thread | None = None
        self._control: dict[str, float | bool] | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="tmo_capture_cam2", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.stop_recording(time.time(), wait=True)
        if self._thread is not None:
            self._thread.join(timeout=3)

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._queue is not None

    def get_latest_frame(self) -> np.ndarray | None:
        with self._lock:
            return None if self._latest is None else self._latest.copy()

    def fps(self) -> float:
        times = self._frame_times
        if len(times) < 10 or times[-1] <= times[0]:
            return 30.0
        return max(5.0, min(60.0, (len(times) - 1) / (times[-1] - times[0])))

    def _signal(self, ok: bool) -> None:
        if ok != self.ok:
            self.ok = ok
            log.warning("camera2_%s index=%d", "back" if ok else "lost", self.index)
            self.events.put(RecorderEvent(type="camera2", message="back" if ok else "lost"))

    def _run(self) -> None:
        cap = None
        seen = 0
        try:
            while not self._stop.is_set():
                if cap is None:
                    cap = reopen_camera(self.index, seen)
                    if cap is None:
                        if self.ok or not self._warned:  # absente dès le lancement : un seul avertissement
                            self._warned = True
                            self.ok = True
                            self._signal(False)
                        self._stop.wait(RETRY_S)
                        continue
                    seen = camera_count()
                    self.resolution, self.supports_1080 = choose_resolution(cap, self._height_pref)
                    log.info("camera2_resolution index=%d size=%dx%d", self.index, *self.resolution)
                ok, frame = cap.read()
                if not ok or frame is None:
                    self._signal(False)
                    # Le fichier de la 2e caméra s'arrête là : repris en cours de route, il se décalerait.
                    self.stop_recording(time.time())
                    cap.release()
                    cap = None
                    self._stop.wait(RETRY_S)
                    continue
                now = time.time()
                self._signal(True)
                self._frame_times.append(now)
                with self._lock:
                    self._latest = frame
                    q = self._queue
                if q is not None:
                    _offer(q, (frame, now))
        finally:
            if cap is not None:
                cap.release()

    def start_recording(self, path: Path, t0: float) -> None:
        """Démarre le fichier de la 2e caméra, calé sur le même instant de départ que la 1re."""
        if not self.ok or self.resolution is None:
            return  # débranchée : la 1re caméra enregistre seule
        frame = self.get_latest_frame()
        if frame is None:
            return
        fps = self.fps()
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (frame.shape[1], frame.shape[0]))
        if not writer.isOpened():
            log.warning("camera2_writer_open_failed path=%s", path)
            return
        control: dict[str, float | bool] = {"t0": t0, "tail_buffer_frames": max(1, int(round(fps))), "target_fps": fps}
        q: queue.Queue[tuple[np.ndarray, float] | None] = queue.Queue(maxsize=120)
        t = threading.Thread(target=Recorder._writer_loop, args=(writer, q, control), name="tmo_writer_cam2", daemon=True)
        t.start()
        with self._lock:
            self._queue, self._writer_thread, self._control = q, t, control
        log.info("camera2_recording_started path=%s", path)

    def stop_recording(self, end_ts: float, wait: bool = False) -> None:
        """Arrête au même instant de fin que la 1re caméra (`end_ts`)."""
        with self._lock:
            q, t, control = self._queue, self._writer_thread, self._control
            self._queue = self._writer_thread = self._control = None
        if q is None or control is None:
            return
        control["end_ts"] = end_ts
        Recorder._enqueue_sentinel(q)
        if wait and t is not None:
            t.join(timeout=5)


class Recorder:
    def __init__(
        self,
        camera_index: int = 0,
        camera_flip: str = "none",
        output_dir: Path | None = None,
        scan_roi_percent: int = 90,
        qr_brightness: int = 0,
        qr_contrast: float = 1.0,
        camera_height: int = 0,
        scan_enabled: bool = True,
        camera2_index: int = -1,
        camera2_height: int = 0,
    ) -> None:
        self.camera_index = camera_index
        self.camera_flip = str(camera_flip or "none").strip().lower()
        self.output_dir = output_dir or default_output_dir()

        # Hauteur voulue : 720, 1080 ou 0 (auto, voir choose_resolution). MJPEG dans tous les cas.
        self._height_pref = int(camera_height)
        self.resolution: tuple[int, int] | None = None
        self.supports_1080: bool | None = None

        self.events: queue.Queue[RecorderEvent] = queue.Queue()

        self._stop_event = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._cameras_seen = 0  # voir reopen_camera
        self._last_frame_at = -math.inf  # time.monotonic() de la dernière image reçue

        self._latest_frame_lock = threading.Lock()
        self._latest_raw_frame: np.ndarray | None = None

        self._fps: float = 30.0
        # Débit réellement délivré par la caméra, mesuré en continu. CAP_PROP_FPS
        # ment presque toujours (30 déclaré, 10-15 livrés dès que l'auto-exposition
        # ralentit le capteur) : écrire le MP4 à la valeur déclarée donne une vidéo
        # accélérée. Voir _effective_fps().
        self._measured_fps: float | None = None
        self._frame_times: deque[float] = deque(maxlen=90)
        self._fps_log_last: float = 0.0

        self._recording_lock = threading.Lock()
        self._recording_order_id: str | None = None
        self._recording_path: Path | None = None
        self._recording_started_at: float | None = None
        self._writer_queue: queue.Queue[tuple[np.ndarray, float] | None] | None = None
        self._writer_thread: threading.Thread | None = None
        self._writer_control: dict[str, float | bool] | None = None
        self._open_failed = False  # dossier vidéo inaccessible : nouvel essai à `_next_open_at`
        self._next_open_at = 0.0

        self.scan_roi_ratio = max(0.1, min(1.0, scan_roi_percent / 100.0))
        self._qr_brightness: int = int(qr_brightness)
        self._qr_contrast: float = float(qr_contrast)
        self._qr_paused: bool = False
        # Mode "lecteur externe" : caméra en film uniquement, la détection
        # QR/Data Matrix dans l'image est désactivée (l'ID commande arrive via
        # une douchette USB HID, voir TmoApp.manual_entry).
        self._scan_enabled: bool = bool(scan_enabled)
        self.scan_cooldown_seconds = 1.0
        self.writer_queue_size = 120

        self.qr_debug_cooldown_seconds = 0.3
        self._last_qr_debug_value: str | None = None
        self._last_qr_debug_time = 0.0

        self._last_scan_value: str | None = None
        self._last_scan_time = 0.0
        self._opencv_qr_detector: cv2.QRCodeDetector | None = None
        try:
            self._opencv_qr_detector = cv2.QRCodeDetector()
        except Exception:
            self._opencv_qr_detector = None

        # Frame skipping for QR scanning (performance optimization)
        self._qr_frame_counter = 0
        self._qr_scan_interval = 2  # Scan every 2nd frame (~15fps at 30fps camera)

        if zbar_decode is not None:
            self._qr_backend: str | None = "pyzbar"
        elif self._opencv_qr_detector is not None:
            self._qr_backend = "opencv"
        else:
            self._qr_backend = None

        self._qr_available = self._qr_backend is not None
        self._qr_error_count: int = 0

        self._dmtx_available = dmtx_decode is not None
        self._dmtx_error_count: int = 0

        # pylibdmtx bloque jusqu'à _DMTX_TIMEOUT_MS quand aucun Data Matrix n'est
        # présent (cas quasi permanent pour un ticket v1, QR uniquement). Comme
        # _scan_and_handle tourne dans le thread de capture caméra, on limite ce
        # coût en ne tentant le scan Data Matrix qu'1 cycle de scan sur
        # _DMTX_SCAN_INTERVAL, pour ne pas throttler le débit du scan QR.
        self._dmtx_frame_counter = 0
        self._dmtx_scan_interval = 5

        self.camera2: SecondCamera | None = None
        self.set_camera2(camera2_index, camera2_height, start=False)

    def set_camera2(self, index: int, height_pref: int = 0, start: bool = True) -> None:
        """Change ou retire la 2e caméra sans toucher à la 1re (-1 = aucune)."""
        old, self.camera2 = self.camera2, None
        if old is not None:
            old.stop()
        if index >= 0 and index != self.camera_index:
            self.camera2 = SecondCamera(index, self.events, height_pref)
            if start:
                self.camera2.start()

    @property
    def qr_available(self) -> bool:
        return self._qr_available

    @property
    def qr_backend(self) -> str | None:
        return self._qr_backend

    @property
    def dmtx_available(self) -> bool:
        return self._dmtx_available

    @property
    def scan_enabled(self) -> bool:
        return self._scan_enabled

    @property
    def measured_fps(self) -> float | None:
        return self._measured_fps

    def _effective_fps(self) -> float:
        """FPS à inscrire dans le MP4 : le débit mesuré, sinon celui déclaré.

        Clampé à [5, 60] pour qu'une mesure aberrante (caméra gelée, machine
        surchargée au démarrage) ne produise pas un conteneur inexploitable.
        """
        fps = self._measured_fps if self._measured_fps else self._fps
        try:
            fps = float(fps)
        except Exception:
            fps = 30.0
        if fps != fps or fps <= 0:  # NaN
            fps = 30.0
        return max(5.0, min(60.0, fps))

    def _record_frame_time(self, now: float) -> None:
        """Met à jour la moyenne glissante du débit caméra."""
        self._last_frame_at = time.monotonic()
        self._frame_times.append(now)
        if len(self._frame_times) < 10:
            return

        span = self._frame_times[-1] - self._frame_times[0]
        if span <= 0:
            return

        self._measured_fps = (len(self._frame_times) - 1) / span

        if now - self._fps_log_last >= 60.0:
            self._fps_log_last = now
            log.info(
                "camera_fps measured=%.1f declared=%.1f index=%d",
                self._measured_fps,
                self._fps,
                self.camera_index,
            )

    @property
    def is_recording(self) -> bool:
        """Une commande est en préparation, même si aucune image n'arrive (voir film_problem)."""
        with self._recording_lock:
            return self._recording_order_id is not None

    @property
    def camera_ok(self) -> bool:
        return time.monotonic() - self._last_frame_at < STALE_S

    @property
    def film_problem(self) -> str:
        """Pourquoi la caméra 1 ne filme pas : "camera", "camera2_only" (la 2e filme seule), "folder", "" si tout va bien."""
        if not self.camera_ok:
            cam2 = self.camera2
            covered = cam2 is not None and (cam2.is_recording if self.is_recording else cam2.ok)
            return "camera2_only" if covered else "camera"
        return "folder" if self._open_failed else ""

    @property
    def recording_order_id(self) -> str | None:
        with self._recording_lock:
            return self._recording_order_id

    def decorate_display_frame(self, frame: np.ndarray) -> np.ndarray:
        """Draw the scan-ROI box and (if recording) the REC indicator.

        Called from the UI thread on the already-downscaled display frame so the
        capture thread stays dedicated to the latency-critical QR-scan path.
        """
        frame = self._draw_scan_roi(frame)
        if self.is_recording and not self.film_problem:
            frame = self._draw_rec_indicator(frame)
        return frame

    def get_latest_raw_frame(self) -> np.ndarray | None:
        with self._latest_frame_lock:
            if self._latest_raw_frame is None:
                return None
            return self._latest_raw_frame.copy()

    def pause_qr(self, paused: bool) -> None:
        self._qr_paused = paused

    def apply_settings(
        self,
        output_dir: Path | None = None,
        scan_roi_percent: int | None = None,
        qr_brightness: int | None = None,
        qr_contrast: float | None = None,
        scan_enabled: bool | None = None,
    ) -> None:
        """Update tunables live, without restarting the camera.

        Used when only QR/ROI/output settings changed (camera index/flip
        unchanged), avoiding the slow camera re-open and black-screen flicker.
        A new output_dir only affects future recordings, not one in progress.
        """
        if output_dir is not None:
            self.output_dir = output_dir
        if scan_roi_percent is not None:
            self.scan_roi_ratio = max(0.1, min(1.0, scan_roi_percent / 100.0))
        if qr_brightness is not None:
            self._qr_brightness = int(qr_brightness)
        if qr_contrast is not None:
            self._qr_contrast = float(qr_contrast)
        if scan_enabled is not None:
            self._scan_enabled = bool(scan_enabled)

    def start(self) -> None:
        if self._capture_thread and self._capture_thread.is_alive():
            return

        self._stop_event.clear()

        cap = self._open_capture()
        if cap is None:
            log.error("camera_open_failed index=%d", self.camera_index)
        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            args=(cap,),
            name="tmo_capture",
            daemon=True,
        )
        self._capture_thread.start()
        if self.camera2 is not None:
            self.camera2.start()

    def _open_capture(self) -> "cv2.VideoCapture | SimulatedCamera | None":
        """Ouvre la caméra 1 (au lancement, puis après une perte) : taille d'image et débit mesurés."""
        cap = reopen_camera(self.camera_index, self._cameras_seen)
        if cap is None:
            return None
        self._cameras_seen = camera_count()
        self.resolution, self.supports_1080 = choose_resolution(cap, self._height_pref)
        log.info("camera_resolution index=%d size=%dx%d", self.camera_index, *self.resolution)

        fps = cap.get(cv2.CAP_PROP_FPS)
        if fps and fps > 1:
            self._fps = float(fps)
        else:
            self._fps = 30.0

        # Mesure du débit réel avant le premier enregistrement : sans elle, un scan
        # immédiat après le lancement ouvrirait le MP4 sur le FPS déclaré.
        self._frame_times.clear()
        self._measured_fps = None
        try:
            # Borné à 1.5 s : start() tourne sur le thread UI lors d'un changement
            # de caméra. Si la mesure n'aboutit pas ici, _capture_loop l'affine en
            # une seconde et la cadence constante du writer corrige la durée.
            warmup_start = time.time()
            probes = 0
            while probes < 15 and (time.time() - warmup_start) < 1.5:
                ok, _frame = cap.read()
                if not ok:
                    break
                probes += 1
                if probes > 2:  # ignore les premières frames (init capteur)
                    self._record_frame_time(time.time())
        except Exception:
            pass

        if self._measured_fps:
            log.info(
                "camera_fps_initial measured=%.1f declared=%.1f index=%d",
                self._measured_fps,
                self._fps,
                self.camera_index,
            )

        return cap

    def stop(self, reason: str = "close") -> None:
        self._stop_event.set()
        if self.camera2 is not None:
            self.camera2.stop()

        if self._capture_thread is not None:
            self._capture_thread.join(timeout=2)  # le thread ferme lui-même la caméra

        self.stop_recording(wait=True, reason=reason)

        self._capture_thread = None

    def stop_recording(self, wait: bool = False, drop_tail: bool = False, reason: str = "unknown") -> None:
        # reason : journal seulement (scan_camera, scan_keyboard, scan_serial, overlay, stop_button, dms, close, config)
        with self._recording_lock:
            order_id = self._recording_order_id
            path = self._recording_path
            q = self._writer_queue
            t = self._writer_thread
            control = self._writer_control

            self._recording_order_id = None
            self._recording_path = None
            self._recording_started_at = None
            self._writer_queue = None
            self._writer_thread = None
            self._writer_control = None
            self._open_failed = False

        # Même instant de fin pour les deux caméras ; scan suivant (drop_tail) : la dernière
        # seconde, où l'on montre déjà le ticket suivant, est retirée des deux fichiers.
        end_ts = time.time() - (TAIL_S if drop_tail else 0.0)
        if control is not None:
            try:
                control["drop_tail"] = bool(drop_tail)
                control["end_ts"] = end_ts
            except Exception:
                pass

        if q is not None:
            self._enqueue_sentinel(q)

        cam2 = self.camera2
        if cam2 is not None:
            cam2.stop_recording(end_ts, wait=wait)

        if wait and t is not None:
            t.join(timeout=5)

        if order_id:
            log.info("recording_stopped order_id=%s path=%s reason=%s", order_id, path, reason)
            self.events.put(
                RecorderEvent(
                    type="recording_stopped",
                    order_id=order_id,
                    message=str(path) if path else None,
                )
            )

    def start_recording(self, order_id: str, carrier_code: str | None = None, source: str = "unknown") -> None:
        """Commence une commande. Son fichier s'ouvre à la première image (_enqueue_recording_frame).

        Sans image, la commande suit son cours (page du site, scan des produits) : la 2e caméra
        filme seule si elle le peut, et la 1re reprend dans un nouveau fichier dès son retour.
        """
        safe_id = sanitize_order_id(order_id)
        self._close_file()  # jamais deux commandes dans un même fichier
        with self._recording_lock:
            self._recording_order_id = safe_id
            self._recording_started_at = time.time()
            self._next_open_at = 0.0
            if not self.camera_ok:
                self._open_files(None)
        self._beep()

        log.info("recording_started order_id=%s carrier_code=%s source=%s", safe_id, carrier_code, source)
        self.events.put(RecorderEvent(type="recording_started", order_id=safe_id, carrier_code=carrier_code))

    def _open_files(self, frame: np.ndarray | None) -> None:
        """Ouvre le fichier de la commande en cours, et celui de la 2e caméra (`_recording_lock` tenu).

        `frame` : image de la caméra 1, à la taille du fichier. None : caméra 1 perdue, la 2e
        caméra filme seule, sous le nom principal (celui que le site demande).
        shortcut: un disque réseau muet fait attendre l'écran ici ; ouvrir hors verrou si le dossier n'est plus local.
        """
        order_id = self._recording_order_id
        cam2 = self.camera2
        if order_id is None or (frame is None and cam2 is None):
            return
        t0 = time.time()
        if cam2 is not None:
            cam2.stop_recording(t0)  # reprise après une perte : les deux fichiers repartent ensemble
        try:
            path = build_video_path(order_id, output_dir=self.output_dir)
            ensure_dir(path.parent)
            if frame is not None:
                self._open_writer(path, frame, t0)
        except OSError as e:
            if not self._open_failed:
                log.error("video_open_failed order_id=%s dir=%s error=%s", order_id, self.output_dir, e)
            self._open_failed = True
            self._next_open_at = time.monotonic() + RETRY_S
            return
        self._open_failed = False
        if cam2 is not None:
            cam2.start_recording(path if frame is None else camera2_path(path), t0)

    def _open_writer(self, path: Path, frame: np.ndarray, t0: float) -> None:
        height, width = frame.shape[:2]
        target_fps = self._effective_fps()
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(path), fourcc, target_fps, (width, height))
        if not writer.isOpened():
            path.unlink(missing_ok=True)  # sinon un fichier vide de plus à chaque essai
            raise OSError("video_writer_open_failed")

        tail_buffer_frames = max(1, int(round(target_fps * TAIL_S)))
        control: dict[str, float | bool] = {
            "t0": t0,
            "drop_tail": False,
            "tail_buffer_frames": int(tail_buffer_frames),
            "target_fps": float(target_fps),
        }

        q: queue.Queue[tuple[np.ndarray, float] | None] = queue.Queue(maxsize=self.writer_queue_size)
        t = threading.Thread(
            target=self._writer_loop,
            args=(writer, q, control),
            name="tmo_writer",
            daemon=True,
        )
        self._recording_path = path
        self._writer_queue, self._writer_thread, self._writer_control = q, t, control
        t.start()
        log.info("recording_file order_id=%s path=%s size=%dx%d", self._recording_order_id, path, width, height)

    def _close_file(self) -> None:
        """Termine proprement le fichier de la caméra 1 (perdue) ; la commande, elle, continue."""
        with self._recording_lock:
            self._open_failed = False
            q, control = self._writer_queue, self._writer_control
            self._writer_queue = self._writer_control = None  # `_writer_thread` gardé : stop() l'attend
        if q is not None and control is not None:
            control["end_ts"] = time.time()
            self._enqueue_sentinel(q)

    def _capture_loop(self, cap: "cv2.VideoCapture | SimulatedCamera | None") -> None:
        failing_since: float | None = None
        try:
            while not self._stop_event.is_set():
                if cap is None:
                    if not self._stop_event.wait(RETRY_S):
                        cap = self._open_capture()
                    continue
                ok, frame = cap.read()
                if not ok or frame is None:
                    now = time.monotonic()
                    failing_since = failing_since or now
                    if now - failing_since < READ_FAIL_S:
                        time.sleep(0.2)
                        continue
                    log.warning("camera_lost index=%d", self.camera_index)
                    self._close_file()
                    cap.release()
                    cap = failing_since = None
                    continue
                failing_since = None
                self._record_frame_time(time.time())

                try:
                    frame = self._apply_camera_flip(frame)
                except Exception:
                    pass

                # Overlays (scan ROI + REC indicator) are drawn later on the UI thread
                # via decorate_display_frame(), on the downscaled display frame. Keeping
                # them off this thread shortens the capture → QR-scan latency.
                with self._latest_frame_lock:
                    self._latest_raw_frame = frame

                self._enqueue_recording_frame(frame)

                # QR scanning with frame skipping for performance
                self._qr_frame_counter += 1
                if self._qr_frame_counter >= self._qr_scan_interval:
                    self._qr_frame_counter = 0
                    self._scan_and_handle(frame)
        finally:
            if cap is not None:
                cap.release()

    def _apply_camera_flip(self, frame: np.ndarray) -> np.ndarray:
        mode = (self.camera_flip or "none").strip().lower()
        if mode in ("none", "0", "off", "false", "no"):
            return frame
        if mode in ("h", "horizontal", "x", "mirror"):
            return cv2.flip(frame, 1)
        if mode in ("v", "vertical", "y"):
            return cv2.flip(frame, 0)
        if mode in ("hv", "vh", "both", "xy", "180"):
            return cv2.flip(frame, -1)
        return frame

    def _emit_qr_debug(self, raw: str, order_id: str | None) -> None:
        raw = str(raw).strip()
        if not raw:
            return

        now = time.time()
        if (
            raw == self._last_qr_debug_value
            and (now - self._last_qr_debug_time) < self.qr_debug_cooldown_seconds
        ):
            return

        self._last_qr_debug_value = raw
        self._last_qr_debug_time = now
        self.events.put(RecorderEvent(type="qr_detected", order_id=order_id, message=raw))

    def _enqueue_recording_frame(self, frame: np.ndarray) -> None:
        with self._recording_lock:
            # Commande commencée ou reprise après une perte de la caméra : nouveau fichier.
            if (
                self._recording_order_id is not None
                and self._writer_queue is None
                and time.monotonic() >= self._next_open_at
            ):
                self._open_files(frame)
            q = self._writer_queue

        if q is not None:
            _offer(q, (frame, time.time()))

    def _process_scan_candidates(self, candidates: list[str]) -> bool:
        """Parse une liste de valeurs décodées (QR ou Data Matrix) et déclenche
        l'enregistrement sur le premier candidat valide. Retourne True si un
        candidat a été traité (l'appelant doit alors arrêter le scan pour cette
        frame)."""
        now = time.time()
        for raw in candidates:
            data = str(raw).strip()

            parsed = parse_qr_value(data)
            order_id, carrier_code = parsed if parsed is not None else (None, None)
            self._emit_qr_debug(data, order_id)
            if order_id is None:
                continue

            if order_id == self._last_scan_value and (now - self._last_scan_time) < self.scan_cooldown_seconds:
                continue

            self._last_scan_value = order_id
            self._last_scan_time = now

            self._handle_order_id(order_id, carrier_code)
            return True

        return False

    def _scan_and_handle(self, frame: np.ndarray) -> None:
        if not self._scan_enabled:
            return
        if not self._qr_available and not self._dmtx_available:
            return
        if self._qr_paused:
            return

        roi = self._extract_scan_roi(frame)

        # Le gris est partagé par pyzbar (QR) et pylibdmtx (Data Matrix).
        gray: np.ndarray | None = None
        if (self._qr_available and self._qr_backend == "pyzbar") or self._dmtx_available:
            try:
                gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
                if self._qr_brightness != 0 or abs(self._qr_contrast - 1.0) > 0.01:
                    gray = cv2.convertScaleAbs(gray, alpha=self._qr_contrast, beta=self._qr_brightness)
            except Exception:
                return

        if self._qr_available and self._qr_backend == "pyzbar" and zbar_decode is not None:
            try:
                if ZBarSymbol is not None:
                    results = zbar_decode(gray, symbols=[ZBarSymbol.QRCODE])
                else:
                    results = zbar_decode(gray)
                self._qr_error_count = 0
            except Exception:
                self._qr_error_count += 1
                if self._opencv_qr_detector is not None:
                    log.warning("qr_backend_switch from=pyzbar to=opencv")
                    self._qr_backend = "opencv"
                    self._qr_error_count = 0
                elif self._qr_error_count >= _QR_ERROR_THRESHOLD:
                    log.error("qr_disabled backend=pyzbar after %d errors", self._qr_error_count)
                    self._qr_available = False
                self.events.put(RecorderEvent(type="error", message="qr_decoder_failed"))
                return

            candidates: list[str] = []
            for res in results:
                if getattr(res, "type", "") != "QRCODE":
                    continue
                raw = getattr(res, "data", b"")
                try:
                    candidates.append(raw.decode("utf-8", errors="ignore").strip())
                except Exception:
                    continue

            if self._process_scan_candidates(candidates):
                return

        elif self._qr_available and self._qr_backend == "opencv":
            detector = self._opencv_qr_detector
            if detector is None:
                self._qr_available = False
            else:
                candidates = []
                try:
                    if hasattr(detector, "detectAndDecodeMulti"):
                        ok, decoded_info, _points, _ = detector.detectAndDecodeMulti(roi)
                        if ok and decoded_info:
                            candidates = [s for s in decoded_info if s]
                    else:
                        data, _points, _ = detector.detectAndDecode(roi)
                        if data:
                            candidates = [data]
                    self._qr_error_count = 0
                except Exception:
                    self._qr_error_count += 1
                    if self._qr_error_count >= _QR_ERROR_THRESHOLD:
                        log.error("qr_disabled backend=opencv after %d errors", self._qr_error_count)
                        self._qr_available = False
                    self.events.put(RecorderEvent(type="error", message="qr_opencv_failed"))
                    return

                if self._process_scan_candidates(candidates):
                    return

        if self._dmtx_available and gray is not None:
            self._dmtx_frame_counter += 1
            if self._dmtx_frame_counter < self._dmtx_scan_interval:
                return
            self._dmtx_frame_counter = 0

            try:
                results = dmtx_decode(gray, timeout=_DMTX_TIMEOUT_MS)
                self._dmtx_error_count = 0
            except Exception:
                self._dmtx_error_count += 1
                if self._dmtx_error_count >= _QR_ERROR_THRESHOLD:
                    log.error("dmtx_disabled after %d errors", self._dmtx_error_count)
                    self._dmtx_available = False
                self.events.put(RecorderEvent(type="error", message="dmtx_decoder_failed"))
                return

            candidates = []
            for res in results:
                raw = getattr(res, "data", b"")
                try:
                    candidates.append(raw.decode("utf-8", errors="ignore").strip())
                except Exception:
                    continue

            if self._process_scan_candidates(candidates):
                return

    def _handle_order_id(self, order_id: str, carrier_code: str | None = None) -> None:
        safe_id = sanitize_order_id(order_id)
        if not is_valid_order_id(safe_id):
            return

        with self._recording_lock:
            current = self._recording_order_id

        if current == safe_id:
            return

        if current is not None:
            self.stop_recording(wait=False, drop_tail=True, reason="scan_camera")

        self.start_recording(safe_id, carrier_code=carrier_code, source="scan_camera")

    def _scan_roi_bounds(self, frame: np.ndarray) -> tuple[int, int, int, int]:
        h, w = frame.shape[:2]
        roi_w = int(w * self.scan_roi_ratio)
        roi_h = int(h * self.scan_roi_ratio)
        x1 = max(0, (w - roi_w) // 2)
        y1 = max(0, (h - roi_h) // 2)
        x2 = min(w, x1 + roi_w)
        y2 = min(h, y1 + roi_h)
        return x1, y1, x2, y2

    def _extract_scan_roi(self, frame: np.ndarray) -> np.ndarray:
        x1, y1, x2, y2 = self._scan_roi_bounds(frame)
        return frame[y1:y2, x1:x2]

    def _draw_scan_roi(self, frame: np.ndarray) -> np.ndarray:
        if not self._scan_enabled:
            return frame

        x1, y1, x2, y2 = self._scan_roi_bounds(frame)
        h, w = frame.shape[:2]

        thickness = max(2, int(min(w, h) * 0.004))
        color = (0, 255, 0) if self._qr_available else (160, 160, 160)

        overlay = frame.copy()
        cv2.rectangle(overlay, (x1, y1), (x2, y2), color, -1)
        alpha = 0.10 if self._qr_available else 0.06
        frame = cv2.addWeighted(overlay, alpha, frame, 1 - alpha, 0)

        cv2.rectangle(frame, (x1, y1), (x2, y2), color, thickness)
        return frame

    def _draw_rec_indicator(self, frame: np.ndarray) -> np.ndarray:
        h, w = frame.shape[:2]
        m = max(10, int(min(w, h) * 0.015))
        r = max(8, int(min(w, h) * 0.02))
        cx = m + r
        cy = m + r

        with self._recording_lock:
            order_id = self._recording_order_id
            started_at = self._recording_started_at

        elapsed = int(time.time() - started_at) if started_at else 0
        timer = f"{elapsed // 60:02d}:{elapsed % 60:02d}"

        lines: list[str] = [f"REC {timer}"]
        if order_id:
            lines.append(order_id)

        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = max(0.65, min(w, h) / 900)
        thickness = max(2, int(font_scale * 2))
        pad = max(6, int(font_scale * 10))
        gap = max(6, int(font_scale * 10))

        sizes = [cv2.getTextSize(t, font, font_scale, thickness) for t in lines]
        text_w = max(s[0][0] for s in sizes)
        text_h_total = sum(s[0][1] for s in sizes) + gap * (len(lines) - 1)

        text_x = cx + r + m
        box_x1 = max(0, text_x - pad)
        box_y1 = max(0, m - pad)
        box_x2 = min(w - 1, box_x1 + text_w + pad * 2)
        box_y2 = min(h - 1, box_y1 + text_h_total + pad * 2)

        overlay = frame.copy()
        cv2.rectangle(overlay, (box_x1, box_y1), (box_x2, box_y2), (0, 0, 0), -1)
        frame = cv2.addWeighted(overlay, 0.45, frame, 0.55, 0)
        cv2.rectangle(frame, (box_x1, box_y1), (box_x2, box_y2), (0, 0, 255), 2)

        cv2.circle(frame, (cx, cy), r, (0, 0, 255), -1)

        y = box_y1 + pad
        for i, t in enumerate(lines):
            (tw, th), _baseline = cv2.getTextSize(t, font, font_scale, thickness)
            y += th
            color = (0, 0, 255) if i == 0 else (255, 255, 255)
            cv2.putText(
                frame,
                t,
                (box_x1 + pad, y),
                font,
                font_scale,
                color,
                thickness,
                cv2.LINE_AA,
            )
            y += gap

        return frame

    @staticmethod
    def _writer_loop(
        writer: cv2.VideoWriter,
        q: queue.Queue[tuple[np.ndarray, float] | None],
        control: dict[str, float | bool],
    ) -> None:
        try:
            tail_buffer_frames = int(control.get("tail_buffer_frames", 0) or 0)
        except Exception:
            tail_buffer_frames = 0
        if tail_buffer_frames < 0:
            tail_buffer_frames = 0

        try:
            target_fps = float(control.get("target_fps", 30.0) or 30.0)
        except Exception:
            target_fps = 30.0
        if target_fps <= 0:
            target_fps = 30.0
        frame_interval = 1.0 / target_fps
        # Plafond de rattrapage : une frame ne comble jamais plus de 3 s de trou
        # (caméra gelée, machine en veille) — sinon on gonflerait le fichier pour rien.
        max_repeats = max(1, int(round(target_fps * 3.0)))

        buffer: deque[tuple[np.ndarray, float]] = deque()
        # Cadence constante : chaque frame occupe autant de slots que sa durée réelle
        # le demande. Garantit que la durée du MP4 == durée réelle filmée, même si
        # le débit caméra varie (auto-exposition) pendant l'enregistrement.
        # `t0` : instant de départ commun aux deux caméras (la 1re image comble l'écart).
        t0 = control.get("t0")
        first_ts: float | None = float(t0) if t0 else None
        frames_written = 0
        last_frame: np.ndarray | None = None

        def _write_frame(frame: np.ndarray, frame_ts: float) -> None:
            nonlocal first_ts, frames_written, last_frame
            try:
                try:
                    ts = datetime.fromtimestamp(float(frame_ts)).strftime("%Y-%m-%d %H:%M:%S")
                    h, w = frame.shape[:2]
                    font = cv2.FONT_HERSHEY_SIMPLEX
                    font_scale = max(0.55, min(w, h) / 1400)
                    thickness = max(1, int(font_scale * 2))
                    (tw, th), _baseline = cv2.getTextSize(ts, font, font_scale, thickness)
                    x = max(8, w - tw - 12)
                    y = max(th + 8, h - 12)
                    cv2.putText(
                        frame,
                        ts,
                        (x, y),
                        font,
                        font_scale,
                        (0, 0, 0),
                        thickness + 2,
                        cv2.LINE_AA,
                    )
                    cv2.putText(
                        frame,
                        ts,
                        (x, y),
                        font,
                        font_scale,
                        (255, 255, 255),
                        thickness,
                        cv2.LINE_AA,
                    )
                except Exception:
                    pass

                if first_ts is None:
                    first_ts = float(frame_ts)

                slot = int(round((float(frame_ts) - first_ts) / frame_interval)) + 1
                repeats = slot - frames_written
                if frames_written == 0:
                    repeats = max(1, repeats)
                repeats = max(0, min(max_repeats, repeats))

                for _ in range(repeats):
                    writer.write(frame)
                frames_written += repeats
                last_frame = frame
            except Exception:
                return

        while True:
            item = q.get()
            if item is None:
                break
            try:
                frame, frame_ts = item
            except Exception:
                continue

            buffer.append((frame, frame_ts))
            while tail_buffer_frames > 0 and len(buffer) > tail_buffer_frames:
                f, ts = buffer.popleft()
                _write_frame(f, ts)

        drop_tail = False
        try:
            drop_tail = bool(control.get("drop_tail", False))
        except Exception:
            drop_tail = False

        end_ts = control.get("end_ts")
        if end_ts is not None:
            # Fin commune aux deux caméras : images jusqu'à `end_ts`, puis la dernière tenue
            # jusqu'à cet instant (3 s au plus : caméra coupée, le fichier s'arrête là).
            for f, ts in buffer:
                if ts <= float(end_ts):
                    _write_frame(f, ts)
            if last_frame is not None and first_ts is not None:
                end_slot = int(round((float(end_ts) - first_ts) / frame_interval)) + 1
                for _ in range(max(0, min(max_repeats, end_slot - frames_written))):
                    writer.write(last_frame)
        elif not drop_tail:
            while buffer:
                f, ts = buffer.popleft()
                _write_frame(f, ts)

        try:
            writer.release()
        except Exception:
            return

    @staticmethod
    def _enqueue_sentinel(q: queue.Queue[tuple[np.ndarray, float] | None]) -> None:
        while True:
            try:
                q.put_nowait(None)
                return
            except queue.Full:
                try:
                    _ = q.get_nowait()
                except queue.Empty:
                    return

    def calibrate_qr(
        self,
        frames: list[np.ndarray],
        roi_ratio: float,
        on_progress: Callable[[int], None] | None = None,
    ) -> tuple[int, float, int]:
        """Grid-search brightness/contrast for best pyzbar detection rate.

        Returns (best_brightness, best_contrast, best_score) where best_score
        is the number of frames (out of len(frames)) where the QR was decoded.
        Returns (0, 1.0, 0) if pyzbar is unavailable or no detections found.
        """
        if not frames or not self._qr_available or zbar_decode is None:
            return 0, 1.0, 0

        brightness_values = [-50, -25, 0, 25, 50]
        contrast_values = [0.5, 0.75, 1.0, 1.5, 2.0, 2.5]
        total_combos = len(brightness_values) * len(contrast_values)
        tested = 0

        best_score = -1
        best_brightness = 0
        best_contrast = 1.0

        for contrast in contrast_values:
            for brightness in brightness_values:
                score = 0
                for frame in frames:
                    h, w = frame.shape[:2]
                    roi_w = int(w * roi_ratio)
                    roi_h = int(h * roi_ratio)
                    x1 = max(0, (w - roi_w) // 2)
                    y1 = max(0, (h - roi_h) // 2)
                    roi = frame[y1:y1 + roi_h, x1:x1 + roi_w]
                    try:
                        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
                        if brightness != 0 or abs(contrast - 1.0) > 0.01:
                            gray = cv2.convertScaleAbs(gray, alpha=contrast, beta=brightness)
                    except Exception:
                        continue
                    try:
                        if ZBarSymbol is not None:
                            results = zbar_decode(gray, symbols=[ZBarSymbol.QRCODE])
                        else:
                            results = zbar_decode(gray)
                        if results:
                            score += 1
                    except Exception:
                        pass

                tested += 1
                if on_progress is not None:
                    on_progress(int(tested / total_combos * 100))

                is_better = score > best_score
                if score == best_score and score > 0:
                    current_dist = abs(brightness) / 100.0 + abs(contrast - 1.0) / 2.0
                    best_dist = abs(best_brightness) / 100.0 + abs(best_contrast - 1.0) / 2.0
                    is_better = current_dist < best_dist

                if is_better:
                    best_score = score
                    best_brightness = brightness
                    best_contrast = contrast

        return best_brightness, best_contrast, max(0, best_score)

    def _beep(self) -> None:
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_OK)
        except Exception:
            try:
                print("\a", end="", flush=True)
            except Exception:
                return
