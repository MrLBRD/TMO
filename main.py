from __future__ import annotations

__version__ = "1.4.0"

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import queue
import socket
import subprocess
import tempfile
import threading
import time
import sys
from typing import Callable
import webbrowser

from tkinter import filedialog, messagebox
import tkinter as tk

import customtkinter as ctk
from PIL import Image
from customtkinter import CTkImage
import cv2

from core import hotkeys, site_client
from core.config import AppConfig, load_config, log_path, save_config, resolve_output_dir, set_last_run_version
from core.product_check import OrderCheck, Row, Verdict, is_product_code
from core.logging_setup import setup_logging
from core.recorder import Recorder, RecorderEvent, SecondCamera, list_cameras, simulation_mode
from core.serial_scanner import SerialScanner, list_serial_ports
from core.storage import (
    clean_old_videos,
    disk_free_bytes,
    ensure_dir,
    format_bytes,
    is_valid_order_id,
    parse_qr_value,
    sanitize_order_id,
)
from core.site_link import PAIR_QR_PREFIX, SiteError, SiteLink, normalize_pair_code, pair, protect_secret, unprotect_secret
from core.updater import prepare_update, run_installer
from core.video_jobs import VideoJobs

import logging
log = logging.getLogger(__name__)

DISPLAY_WIDTH = 960
# Résolution par caméra (0 = auto : 1080p si la caméra le tient, sinon 720p). Pas de 4K.
RESOLUTIONS = {"Auto": 0, "1080p": 1080, "720p": 720}
DISPLAY_HEIGHT = 540

DISK_WARN_FREE_BYTES = 10 * 1024 * 1024 * 1024
DISK_CRIT_FREE_BYTES = 2 * 1024 * 1024 * 1024

# Chrome path cache for faster URL opening
_chrome_path_cache: str | None = None
_chrome_path_checked: bool = False


def _get_chrome_path() -> str | None:
    """Get Chrome executable path (cached for performance)."""
    global _chrome_path_cache, _chrome_path_checked
    if _chrome_path_checked:
        return _chrome_path_cache

    _chrome_path_checked = True
    if os.name != "nt":
        return None

    possible_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
    ]
    for path in possible_paths:
        if os.path.exists(path):
            _chrome_path_cache = path
            return _chrome_path_cache
    return None


def resource_path(rel: str) -> str:
    """
    Return absolute path to resource, working for dev and PyInstaller (--onefile).
    """
    base = getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    return str(Path(base) / rel)


def _resolution_label(height: int) -> str:
    return next((k for k, v in RESOLUTIONS.items() if v == height), "Auto")


def _resolution_choices(supports_1080: bool | None) -> list[str]:
    """1080p proposé sauf si la caméra l'a déjà refusé."""
    return [k for k in RESOLUTIONS if not (k == "1080p" and supports_1080 is False)]


def _size_text(size: tuple[int, int] | None) -> str:
    return f"{size[0]}×{size[1]}" if size and size[0] > 0 else ""


class ConfigWindow(ctk.CTkToplevel):
    def __init__(
        self,
        parent: ctk.CTk,
        config: AppConfig,
        on_apply: Callable[[AppConfig], None],
        recorder: "Recorder",
        on_pair: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)

        self._on_apply = on_apply
        self._on_pair = on_pair
        self._initial_config = config
        self._recorder = recorder
        self._preview_photo: CTkImage | None = None
        self._preview_after_id: str | None = None
        self._cam2_photo: CTkImage | None = None
        self._cam2_preview: SecondCamera | None = None  # 2e caméra choisie ici, pas encore enregistrée
        recorder.pause_qr(True)

        self.title("Configuration")
        self.geometry("680x700")

        # Buttons + error always visible at the bottom (outside the scroll)
        # Pack order with side="bottom": first packed = lowest position
        _btn_bar = ctk.CTkFrame(self)
        _btn_bar.pack(side="bottom", fill="x", padx=12, pady=(4, 8))

        self.error_label = ctk.CTkLabel(self, text="", text_color="#ef4444", anchor="w")
        self.error_label.pack(side="bottom", fill="x", padx=12, pady=(0, 2))
        _btn_bar.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(_btn_bar, text="Annuler", command=self._on_cancel).grid(
            row=0, column=1, padx=(6, 0), pady=0
        )
        ctk.CTkButton(_btn_bar, text="Enregistrer", command=self._on_save).grid(
            row=0, column=2, padx=(6, 0), pady=0
        )

        # Scrollable content area
        self._scroll = ctk.CTkScrollableFrame(self)
        self._scroll.pack(fill="both", expand=True)
        self._scroll.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(self._scroll, text="Camera index").grid(
            row=0, column=0, sticky="w", padx=12, pady=(12, 6)
        )
        self.camera_var = tk.StringVar(value=str(config.camera_index))
        self.camera_menu = ctk.CTkOptionMenu(self._scroll, variable=self.camera_var, values=[str(config.camera_index)])
        self.camera_menu.grid(row=0, column=1, sticky="ew", padx=12, pady=(12, 6))
        self.refresh_button = ctk.CTkButton(self._scroll, text="Rafraîchir", command=self._refresh_cameras)
        self.refresh_button.grid(row=0, column=2, sticky="e", padx=(0, 12), pady=(12, 6))

        # Réglages des caméras : flip, résolution, 2e caméra (un cadre pour ne pas renuméroter la grille)
        cams = ctk.CTkFrame(self._scroll, fg_color="transparent")
        cams.grid(row=1, column=0, columnspan=3, sticky="ew")
        cams.grid_columnconfigure(1, weight=1)
        # Même colonne de libellés que le reste de la fenêtre.
        self.after(50, lambda: cams.grid_columnconfigure(0, minsize=self._scroll.grid_bbox(0, 0)[2]))

        ctk.CTkLabel(cams, text="Flip caméra").grid(
            row=0, column=0, sticky="w", padx=12, pady=6
        )
        self.flip_var = tk.StringVar(value=(config.camera_flip or "none"))
        self.flip_menu = ctk.CTkOptionMenu(
            cams,
            variable=self.flip_var,
            values=["none", "horizontal", "vertical", "both"],
        )
        self.flip_menu.grid(row=0, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        ctk.CTkLabel(cams, text="Résolution").grid(row=1, column=0, sticky="w", padx=12, pady=6)
        self.height_var = tk.StringVar(value=_resolution_label(config.camera_height))
        ctk.CTkOptionMenu(
            cams, variable=self.height_var, values=_resolution_choices(recorder.supports_1080)
        ).grid(row=1, column=1, sticky="ew", padx=12, pady=6)
        ctk.CTkLabel(cams, text=_size_text(recorder.resolution), text_color="#9ca3af", width=90, anchor="w").grid(
            row=1, column=2, sticky="w", padx=(0, 12), pady=6
        )

        ctk.CTkLabel(cams, text="2e caméra", font=("Arial", 13, "bold"), anchor="w").grid(
            row=2, column=0, sticky="w", padx=12, pady=(12, 6)
        )
        self.camera2_on = tk.BooleanVar(value=config.camera2_index >= 0)
        ctk.CTkSwitch(
            cams, text="Activée", variable=self.camera2_on, command=self._on_camera2_change
        ).grid(row=2, column=1, sticky="w", padx=12, pady=(12, 6))

        ctk.CTkLabel(cams, text="Caméra").grid(row=3, column=0, sticky="w", padx=12, pady=6)
        self.camera2_var = tk.StringVar(value=str(max(config.camera2_index, 0)))
        self.camera2_menu = ctk.CTkOptionMenu(
            cams, variable=self.camera2_var, values=[self.camera2_var.get()],
            command=lambda _v: self._on_camera2_change(),
        )
        self.camera2_menu.grid(row=3, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        cam2 = recorder.camera2
        ctk.CTkLabel(cams, text="Résolution").grid(row=4, column=0, sticky="w", padx=12, pady=6)
        self.height2_var = tk.StringVar(value=_resolution_label(config.camera2_height))
        ctk.CTkOptionMenu(
            cams, variable=self.height2_var,
            values=_resolution_choices(cam2.supports_1080 if cam2 is not None else None),
            command=lambda _v: self._on_camera2_change(),
        ).grid(row=4, column=1, sticky="ew", padx=12, pady=6)
        ctk.CTkLabel(
            cams, text=_size_text(cam2.resolution if cam2 is not None else None), text_color="#9ca3af", width=90, anchor="w"
        ).grid(row=4, column=2, sticky="w", padx=(0, 12), pady=6)

        self.camera2_preview_label = ctk.CTkLabel(cams, text="Caméra 2 éteinte", width=280, height=158)
        self.camera2_preview_label.grid(row=5, column=0, columnspan=3, padx=12, pady=(6, 0))
        ctk.CTkLabel(
            cams, text="Elle filme la table en plus de la caméra 1. Débranchée, la caméra 1 continue seule.",
            font=("Arial", 11), text_color="#9ca3af",
        ).grid(row=6, column=0, columnspan=3, padx=12, pady=(2, 4))

        ctk.CTkLabel(self._scroll, text="Dossier vidéos").grid(
            row=2, column=0, sticky="w", padx=12, pady=6
        )
        self.output_entry = ctk.CTkEntry(self._scroll)
        self.output_entry.insert(0, config.output_dir)
        self.output_entry.grid(row=2, column=1, sticky="ew", padx=12, pady=6)
        ctk.CTkButton(self._scroll, text="Choisir", command=self._browse_output_dir).grid(
            row=2, column=2, sticky="e", padx=(0, 12), pady=6
        )

        ctk.CTkLabel(self._scroll, text="Rétention (jours)").grid(
            row=3, column=0, sticky="w", padx=12, pady=6
        )
        self.retention_entry = ctk.CTkEntry(self._scroll)
        self.retention_entry.insert(0, str(config.retention_days))
        self.retention_entry.grid(row=3, column=1, sticky="ew", padx=12, pady=6)

        ctk.CTkLabel(self._scroll, text="Durée max enreg. (min)").grid(
            row=4, column=0, sticky="w", padx=12, pady=6
        )
        self.max_rec_entry = ctk.CTkEntry(self._scroll)
        self.max_rec_entry.insert(0, str(config.max_recording_minutes))
        self.max_rec_entry.grid(row=4, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        ctk.CTkLabel(self._scroll, text="Site").grid(
            row=5, column=0, sticky="w", padx=12, pady=6
        )
        self.site_entry = ctk.CTkEntry(self._scroll)
        self.site_entry.insert(0, config.site_url)
        self.site_entry.grid(row=5, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        # Chrome status indicator
        ctk.CTkLabel(self._scroll, text="Chrome").grid(
            row=6, column=0, sticky="w", padx=12, pady=6
        )
        self.chrome_status_label = ctk.CTkLabel(self._scroll, text="Détection...", anchor="w")
        self.chrome_status_label.grid(row=6, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        # Separator
        ctk.CTkFrame(self._scroll, height=2, fg_color="#3f3f46").grid(
            row=7, column=0, columnspan=3, sticky="ew", padx=12, pady=12
        )

        # Mode de lecture (caméra QR/DataMatrix vs douchette USB externe)
        ctk.CTkLabel(self._scroll, text="Mode de lecture").grid(
            row=8, column=0, sticky="w", padx=12, pady=6
        )
        self._input_mode_labels = {
            "camera": "Caméra (QR/DataMatrix intégré)",
            "external_scanner_keyboard": "Douchette USB — mode clavier (HID)",
            "external_scanner_serial": "Douchette USB — mode port série (USB-COM)",
        }
        self._input_mode_values = {v: k for k, v in self._input_mode_labels.items()}
        self.input_mode_var = tk.StringVar(
            value=self._input_mode_labels.get(config.input_mode, self._input_mode_labels["camera"])
        )
        self.input_mode_menu = ctk.CTkOptionMenu(
            self._scroll,
            variable=self.input_mode_var,
            values=list(self._input_mode_labels.values()),
            command=self._on_input_mode_change,
        )
        self.input_mode_menu.grid(row=8, column=1, columnspan=2, sticky="ew", padx=12, pady=6)
        ctk.CTkLabel(
            self._scroll,
            text="En mode douchette, la caméra filme uniquement (pas de scan QR). Mode clavier :"
            " la douchette \"tape\" l'ID dans le champ principal (la fenêtre TMO doit avoir le"
            " focus au moment du scan). Mode port série : lu en tâche de fond, sans besoin de focus"
            " (ex. Tera 9000 en \"USB-COM Virtual Serial Port Mode\").",
            font=("Arial", 11), text_color="#9ca3af", anchor="w", justify="left", wraplength=560,
        ).grid(row=9, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 6))

        # Port série (uniquement pertinent en mode "external_scanner_serial")
        ctk.CTkLabel(self._scroll, text="Port série").grid(
            row=10, column=0, sticky="w", padx=12, pady=6
        )
        self.serial_port_var = tk.StringVar(value=config.scanner_serial_port or "(aucun détecté)")
        self.serial_port_menu = ctk.CTkOptionMenu(
            self._scroll, variable=self.serial_port_var, values=[self.serial_port_var.get()]
        )
        self.serial_port_menu.grid(row=10, column=1, sticky="ew", padx=12, pady=6)
        self.serial_refresh_button = ctk.CTkButton(
            self._scroll, text="Rafraîchir", command=self._refresh_serial_ports
        )
        self.serial_refresh_button.grid(row=10, column=2, sticky="e", padx=(0, 12), pady=6)

        ctk.CTkLabel(self._scroll, text="Vitesse (baud)").grid(
            row=11, column=0, sticky="w", padx=12, pady=6
        )
        self.serial_baud_entry = ctk.CTkEntry(self._scroll)
        self.serial_baud_entry.insert(0, str(config.scanner_serial_baud))
        self.serial_baud_entry.grid(row=11, column=1, columnspan=2, sticky="ew", padx=12, pady=6)

        # QR detection settings
        ctk.CTkLabel(self._scroll, text="Réglages détection QR", font=("Arial", 13, "bold"), anchor="w").grid(
            row=12, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 6)
        )

        ctk.CTkLabel(self._scroll, text="Zone scan (%)").grid(
            row=13, column=0, sticky="w", padx=12, pady=6
        )
        self.roi_var = tk.IntVar(value=int(config.scan_roi_percent))
        self.roi_slider = ctk.CTkSlider(
            self._scroll, from_=50, to=100, number_of_steps=50, variable=self.roi_var,
            command=self._on_slider_change,
        )
        self.roi_slider.grid(row=13, column=1, sticky="ew", padx=12, pady=6)
        self.roi_value_label = ctk.CTkLabel(self._scroll, text=f"{config.scan_roi_percent}%", width=50, anchor="w")
        self.roi_value_label.grid(row=13, column=2, sticky="w", padx=(0, 12), pady=6)

        ctk.CTkLabel(self._scroll, text="Luminosité QR").grid(
            row=14, column=0, sticky="w", padx=12, pady=6
        )
        self.brightness_var = tk.IntVar(value=int(config.qr_brightness))
        self.brightness_slider = ctk.CTkSlider(
            self._scroll, from_=-100, to=100, number_of_steps=200, variable=self.brightness_var,
            command=self._on_slider_change,
        )
        self.brightness_slider.grid(row=14, column=1, sticky="ew", padx=12, pady=6)
        b_sign = "+" if config.qr_brightness >= 0 else ""
        self.brightness_value_label = ctk.CTkLabel(self._scroll, text=f"{b_sign}{config.qr_brightness}", width=50, anchor="w")
        self.brightness_value_label.grid(row=14, column=2, sticky="w", padx=(0, 12), pady=6)

        ctk.CTkLabel(self._scroll, text="Contraste QR").grid(
            row=15, column=0, sticky="w", padx=12, pady=6
        )
        self.contrast_var = tk.DoubleVar(value=float(config.qr_contrast))
        self.contrast_slider = ctk.CTkSlider(
            self._scroll, from_=0.5, to=3.0, number_of_steps=25, variable=self.contrast_var,
            command=self._on_slider_change,
        )
        self.contrast_slider.grid(row=15, column=1, sticky="ew", padx=12, pady=6)
        self.contrast_value_label = ctk.CTkLabel(self._scroll, text=f"{config.qr_contrast:.2f}", width=50, anchor="w")
        self.contrast_value_label.grid(row=15, column=2, sticky="w", padx=(0, 12), pady=6)

        # Camera preview for QR calibration
        self.preview_label = ctk.CTkLabel(self._scroll, text="En attente de la caméra...", width=560, height=315)
        self.preview_label.grid(row=16, column=0, columnspan=3, padx=12, pady=(6, 0))
        ctk.CTkLabel(
            self._scroll, text="Aperçu niveaux de gris — image exacte analysée par le scanner QR",
            font=("Arial", 11), text_color="#9ca3af",
        ).grid(row=17, column=0, columnspan=3, padx=12, pady=(2, 4))

        # Auto-calibration
        self.calibration_label = ctk.CTkLabel(
            self._scroll, text="Cadrez un QR code puis cliquez Calibrer",
            anchor="w", text_color="#9ca3af", font=("Arial", 11),
        )
        self.calibration_label.grid(row=18, column=0, columnspan=2, sticky="ew", padx=12, pady=(4, 6))
        self.calibrate_button = ctk.CTkButton(
            self._scroll, text="Calibrer", width=100, command=self._start_calibration
        )
        self.calibrate_button.grid(row=18, column=2, sticky="e", padx=12, pady=(4, 6))

        # Separator 2
        ctk.CTkFrame(self._scroll, height=2, fg_color="#3f3f46").grid(
            row=19, column=0, columnspan=3, sticky="ew", padx=12, pady=8
        )

        # Version and update section
        ctk.CTkLabel(self._scroll, text="Version").grid(
            row=20, column=0, sticky="w", padx=12, pady=6
        )
        self.version_label = ctk.CTkLabel(self._scroll, text=f"v{__version__}", anchor="w")
        self.version_label.grid(row=20, column=1, sticky="w", padx=12, pady=6)

        # Association au site (vidéo de préparation à la demande) : code affiché par WCBM
        ctk.CTkLabel(self._scroll, text="Code d'association").grid(
            row=21, column=0, sticky="w", padx=12, pady=6
        )
        self.pair_entry = ctk.CTkEntry(
            self._scroll,
            placeholder_text="Poste associé" if config.video_key_id else "XXXX-XXXX-XXXX",
        )
        self.pair_entry.grid(row=21, column=1, sticky="ew", padx=12, pady=6)
        ctk.CTkButton(self._scroll, text="Associer", width=90, command=self._on_pair_clicked).grid(
            row=21, column=2, sticky="e", padx=(0, 12), pady=6
        )

        self._refresh_serial_ports(preselect=config.scanner_serial_port)
        self._apply_input_mode_state(config.input_mode)

        self.grab_set()
        self._camera_refreshing = False
        self.after(10, lambda: self._refresh_cameras_async(max_index=10))
        self.after(50, self._detect_chrome)
        self.after(100, self._update_preview)

        try:
            self.attributes("-topmost", True)
        except Exception:
            pass
        try:
            self.lift()
        except Exception:
            pass

    def destroy(self) -> None:
        self._stop_cam2_preview()
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except Exception:
                pass
            self._preview_after_id = None
        self._recorder.pause_qr(False)
        super().destroy()

    def _on_input_mode_change(self, _label: str | None = None) -> None:
        value = self._input_mode_values.get(self.input_mode_var.get(), "camera")
        self._apply_input_mode_state(value)

    def _apply_input_mode_state(self, input_mode: str) -> None:
        qr_state = "disabled" if input_mode != "camera" else "normal"
        for widget in (self.roi_slider, self.brightness_slider, self.contrast_slider, self.calibrate_button):
            try:
                widget.configure(state=qr_state)
            except Exception:
                pass

        serial_state = "normal" if input_mode == "external_scanner_serial" else "disabled"
        for widget in (self.serial_port_menu, self.serial_refresh_button, self.serial_baud_entry):
            try:
                widget.configure(state=serial_state)
            except Exception:
                pass

    def _refresh_serial_ports(self, preselect: str | None = None) -> None:
        ports = list_serial_ports()
        values = [f"{device} — {desc}" for device, desc in ports] or ["(aucun détecté)"]
        self.serial_port_menu.configure(values=values)

        target = preselect if preselect is not None else self._serial_port_device()
        for device, desc in ports:
            if device == target:
                self.serial_port_var.set(f"{device} — {desc}")
                return
        self.serial_port_var.set(values[0])

    def _serial_port_device(self) -> str:
        # "COM5 — USB Serial Device (COM5)" -> "COM5"
        return self.serial_port_var.get().split(" — ", 1)[0].strip()

    def _on_slider_change(self, _=None) -> None:
        roi = int(self.roi_var.get())
        self.roi_value_label.configure(text=f"{roi}%")

        b = int(self.brightness_var.get())
        sign = "+" if b >= 0 else ""
        self.brightness_value_label.configure(text=f"{sign}{b}")

        c = float(self.contrast_var.get())
        self.contrast_value_label.configure(text=f"{c:.2f}")

    def _update_preview(self) -> None:
        if not self.winfo_exists():
            return

        frame = self._recorder.get_latest_raw_frame()
        if frame is not None:
            try:
                brightness = int(self.brightness_var.get())
                contrast = float(self.contrast_var.get())
                roi_ratio = int(self.roi_var.get()) / 100.0

                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if brightness != 0 or abs(contrast - 1.0) > 0.01:
                    gray = cv2.convertScaleAbs(gray, alpha=contrast, beta=brightness)

                h, w = gray.shape[:2]
                roi_w = int(w * roi_ratio)
                roi_h = int(h * roi_ratio)
                x1 = (w - roi_w) // 2
                y1 = (h - roi_h) // 2
                cv2.rectangle(gray, (x1, y1), (x1 + roi_w, y1 + roi_h), 255, 2)

                resized = cv2.resize(gray, (560, 315))
                img = Image.fromarray(resized)
                photo = CTkImage(light_image=img, dark_image=img, size=(560, 315))
                self._preview_photo = photo
                self.preview_label.configure(image=photo, text="")
            except Exception:
                pass

        self._update_cam2_preview()
        self._preview_after_id = self.after(100, self._update_preview)

    def _camera2_index(self) -> int:
        """Index choisi pour la 2e caméra, -1 si éteinte ou illisible."""
        if not self.camera2_on.get():
            return -1
        try:
            return int((self.camera2_var.get().strip().split() or ["-1"])[0])
        except ValueError:
            return -1

    def _stop_cam2_preview(self) -> None:
        cam, self._cam2_preview = self._cam2_preview, None
        if cam is not None:
            threading.Thread(target=cam.stop, name="tmo_cam2_preview_stop", daemon=True).start()

    def _on_camera2_change(self) -> None:
        """Aperçu de la caméra choisie : celle qui tourne déjà, sinon ouverte le temps de la fenêtre."""
        self._stop_cam2_preview()
        index = self._camera2_index()
        running = self._recorder.camera2
        if index < 0 or index == self._recorder.camera_index or (running is not None and running.index == index):
            return
        self._cam2_preview = SecondCamera(index, queue.Queue(), RESOLUTIONS.get(self.height2_var.get(), 0))
        self._cam2_preview.start()

    def _update_cam2_preview(self) -> None:
        index = self._camera2_index()
        running = self._recorder.camera2
        if index == self._recorder.camera_index:
            self.camera2_preview_label.configure(image=None, text="Déjà la caméra 1")
            return
        cam = self._cam2_preview or (running if running is not None and running.index == index else None)
        frame = cam.get_latest_frame() if cam is not None else None
        if frame is None:
            self.camera2_preview_label.configure(
                image=None, text="Caméra 2 éteinte" if index < 0 else "Caméra 2 : pas d'image"
            )
            return
        try:
            rgb = cv2.cvtColor(cv2.resize(frame, (280, 158)), cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            self._cam2_photo = CTkImage(light_image=img, dark_image=img, size=(280, 158))
            self.camera2_preview_label.configure(image=self._cam2_photo, text="")
        except Exception:
            pass

    def _detect_chrome(self) -> None:
        try:
            if os.name == "nt":
                possible_paths = [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                ]
                for path in possible_paths:
                    if os.path.exists(path):
                        self.chrome_status_label.configure(text=f"✓ Trouvé : {path}", text_color="#10b981")
                        return
                self.chrome_status_label.configure(text="✗ Non trouvé (utilisera navigateur par défaut)", text_color="#f59e0b")
            else:
                self.chrome_status_label.configure(text="Non Windows", text_color="#9ca3af")
        except Exception:
            self.chrome_status_label.configure(text="Erreur détection", text_color="#9ca3af")

    def _start_calibration(self) -> None:
        if not self._recorder.qr_available:
            self.calibration_label.configure(text="Scanner QR non disponible", text_color="#ef4444")
            return
        if self._recorder.qr_backend != "pyzbar":
            self.calibration_label.configure(
                text="Calibration disponible uniquement avec pyzbar", text_color="#f59e0b"
            )
            return

        self.calibrate_button.configure(state="disabled", text="Capture...")
        self.calibration_label.configure(text="Capture des frames en cours...", text_color="#9ca3af")
        roi_ratio = int(self.roi_var.get()) / 100.0

        def _work() -> None:
            frames: list = []
            for _ in range(30):
                frame = self._recorder.get_latest_raw_frame()
                if frame is not None:
                    frames.append(frame)
                time.sleep(0.05)

            if not frames:
                self.after(0, lambda: self._calibration_failed("Aucune frame capturée — caméra active ?"))
                return

            self.after(0, lambda n=len(frames): self.calibration_label.configure(
                text=f"Analyse de {n} frames...", text_color="#9ca3af"
            ))
            self.after(0, lambda: self.calibrate_button.configure(text="Analyse..."))

            def on_progress(p: int) -> None:
                self.after(0, lambda pct=p: self.calibration_label.configure(
                    text=f"Analyse... {pct}%", text_color="#9ca3af"
                ))

            b, c, score = self._recorder.calibrate_qr(frames, roi_ratio, on_progress)

            if score == 0:
                self.after(0, lambda: self._calibration_failed(
                    "Aucun QR code détecté — cadrez un QR code et réessayez"
                ))
            else:
                self.after(0, lambda: self._calibration_done(b, c, score, len(frames)))

        threading.Thread(target=_work, name="tmo_calibrate", daemon=True).start()

    def _calibration_failed(self, msg: str) -> None:
        if not self.winfo_exists():
            return
        self.calibration_label.configure(text=msg, text_color="#ef4444")
        self.calibrate_button.configure(state="normal", text="Calibrer")

    def _calibration_done(self, brightness: int, contrast: float, score: int, total: int) -> None:
        if not self.winfo_exists():
            return
        self.brightness_var.set(brightness)
        self.contrast_var.set(contrast)
        self._on_slider_change()
        pct = int(score / total * 100)
        self.calibration_label.configure(
            text=f"Réglages optimaux trouvés — {pct}% de détection ({score}/{total} frames) — pensez à Enregistrer",
            text_color="#10b981",
        )
        self.calibrate_button.configure(state="normal", text="Calibrer")

    def _refresh_cameras(self) -> None:
        self._refresh_cameras_async(max_index=20)

    def _refresh_cameras_async(self, max_index: int = 20) -> None:
        if getattr(self, "_camera_refreshing", False):
            return

        self._camera_refreshing = True
        try:
            self.refresh_button.configure(state="disabled")
        except Exception:
            pass

        # Caméras déjà ouvertes : jamais rouvertes pour la sonde (ça couperait leur image).
        busy = {self._recorder.camera_index}
        for cam in (self._recorder.camera2, self._cam2_preview):
            if cam is not None:
                busy.add(cam.index)

        def _work() -> None:
            cameras = list_cameras(max_index=max_index, skip=busy)
            self.after(0, lambda: self._apply_camera_list(cameras))

        threading.Thread(target=_work, name="tmo_list_cameras", daemon=True).start()

    def _apply_camera_list(self, cameras: list[tuple[int, int | None, int | None]]) -> None:
        # Check if window still exists
        if not self.winfo_exists():
            return

        values: list[str] = []
        for idx, w, h in cameras:
            if w is not None and h is not None:
                values.append(f"{idx} ({w}x{h})")
            else:
                values.append(str(idx))

        current = self.camera_var.get().strip()
        if not values:
            values = [current or str(self._initial_config.camera_index)]

        current_idx: int | None = None
        if current:
            try:
                current_idx = int(current.split()[0])
            except ValueError:
                current_idx = None

        selected = None
        if current_idx is not None:
            for v in values:
                try:
                    if int(v.split()[0]) == current_idx:
                        selected = v
                        break
                except ValueError:
                    continue

        if selected is None:
            selected = values[0]

        try:
            self.camera_menu.configure(values=values)
            self.camera_var.set(selected)
            self.camera2_menu.configure(values=values)
            current2 = self.camera2_var.get().strip().split()[:1]
            self.camera2_var.set(next((v for v in values if v.split()[:1] == current2), values[-1]))
        except Exception:
            pass

        self._camera_refreshing = False
        try:
            self.refresh_button.configure(state="normal")
        except Exception:
            pass

    def _browse_output_dir(self) -> None:
        initial = str(resolve_output_dir(self._initial_config))
        selected = filedialog.askdirectory(initialdir=initial)
        if not selected:
            return
        self.output_entry.delete(0, "end")
        self.output_entry.insert(0, selected)

    def _on_cancel(self) -> None:
        self.destroy()

    def _on_pair_clicked(self) -> None:
        code = self.pair_entry.get().strip()
        if not normalize_pair_code(code):
            self.error_label.configure(text="Code d'association invalide (XXXX-XXXX-XXXX)")
            return
        self.error_label.configure(text="")
        self.pair_entry.delete(0, "end")
        if self._on_pair is not None:
            self._on_pair(code)

    def _on_save(self) -> None:
        self.error_label.configure(text="")

        try:
            camera_index = int((self.camera_var.get().strip().split() or ["0"])[0])
        except ValueError:
            self.error_label.configure(text="Camera index invalide")
            return

        try:
            retention_days = int(self.retention_entry.get().strip() or "45")
        except ValueError:
            self.error_label.configure(text="Rétention invalide")
            return

        if retention_days <= 0:
            self.error_label.configure(text="La rétention doit être > 0")
            return

        try:
            max_recording_minutes = int(self.max_rec_entry.get().strip() or "15")
        except ValueError:
            self.error_label.configure(text="Durée max enregistrement invalide")
            return

        if max_recording_minutes < 1:
            self.error_label.configure(text="La durée max doit être >= 1 minute")
            return

        site_url = self.site_entry.get().strip()
        if site_url and not (site_url.startswith("https://") or site_url.startswith("http://")):
            self.error_label.configure(text="L'URL du site doit commencer par https:// ou http://")
            return

        input_mode = self._input_mode_values.get(self.input_mode_var.get(), "camera")

        scanner_serial_port = self._serial_port_device()
        if scanner_serial_port.startswith("("):  # "(aucun détecté)"
            scanner_serial_port = ""

        try:
            scanner_serial_baud = int(self.serial_baud_entry.get().strip() or "9600")
        except ValueError:
            self.error_label.configure(text="Vitesse (baud) invalide")
            return

        if input_mode == "external_scanner_serial" and not scanner_serial_port:
            self.error_label.configure(text="Sélectionnez un port série pour la douchette")
            return

        camera2_index = self._camera2_index()
        if camera2_index == camera_index:
            self.error_label.configure(text="La 2e caméra doit être une autre caméra que la 1re")
            return
        # L'aperçu libère la caméra avant que l'enregistreur ne l'ouvre.
        self._stop_cam2_preview()

        cfg = AppConfig(
            camera_index=camera_index,
            camera_height=RESOLUTIONS.get(self.height_var.get(), 0),
            camera2_index=camera2_index,
            camera2_height=RESOLUTIONS.get(self.height2_var.get(), 0),
            camera_flip=self.flip_var.get().strip(),
            output_dir=self.output_entry.get().strip(),
            retention_days=retention_days,
            max_recording_minutes=max_recording_minutes,
            site_url=site_url,
            scan_roi_percent=int(self.roi_var.get()),
            qr_brightness=int(self.brightness_var.get()),
            qr_contrast=round(float(self.contrast_var.get()), 2),
            input_mode=input_mode,
            scanner_serial_port=scanner_serial_port,
            scanner_serial_baud=scanner_serial_baud,
        )

        self._on_apply(cfg)
        self.destroy()


class OverlayWindow(ctk.CTkToplevel):
    def __init__(
        self,
        parent: ctk.CTk,
        on_start: Callable[[str], None],
        on_stop: Callable[[], None],
    ) -> None:
        super().__init__(parent)

        self._start_cb = on_start
        self._stop_cb = on_stop

        self._drag_start_x = 0
        self._drag_start_y = 0
        self._win_start_x = 0
        self._win_start_y = 0
        self._clickthrough_enabled = False

        self.title("TMO")
        self.geometry("200x70+20+20")
        self.resizable(False, False)

        try:
            self.attributes("-topmost", True)
        except Exception:
            pass
        try:
            self.attributes("-alpha", 0.92)
        except Exception:
            pass
        try:
            self.overrideredirect(True)
        except Exception:
            pass

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        body = ctk.CTkFrame(self)
        body.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        body.grid_columnconfigure(1, weight=1)

        self._dot = ctk.CTkLabel(body, text="●", text_color="#9ca3af", width=32, font=("Arial", 24, "bold"))
        self._dot.grid(row=0, column=0, sticky="w", padx=(8, 6), pady=(8, 0))

        self.status_label = ctk.CTkLabel(body, text="PRÊT", anchor="w", font=("Arial", 24, "bold"), text_color="#d1d5db")
        self.status_label.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(8, 0))

        self.order_id_label = ctk.CTkLabel(body, text="", anchor="w", font=("Arial", 13, "bold"))
        self.order_id_label.grid(row=1, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 8))

        body.bind("<ButtonPress-1>", self._start_move)
        body.bind("<B1-Motion>", self._do_move)
        self._dot.bind("<ButtonPress-1>", self._start_move)
        self._dot.bind("<B1-Motion>", self._do_move)
        self.status_label.bind("<ButtonPress-1>", self._start_move)
        self.status_label.bind("<B1-Motion>", self._do_move)
        self.order_id_label.bind("<ButtonPress-1>", self._start_move)
        self.order_id_label.bind("<B1-Motion>", self._do_move)

        try:
            self.lift()
        except Exception:
            pass

        if os.name == "nt":
            self.after(120, self._clickthrough_loop)

    def set_status(self, text: str) -> None:
        t = str(text or "").strip()
        order_id: str | None = None
        try:
            # Only extract order ID from "Enregistrement en cours : XXXXX" format
            if "Enregistrement en cours" in t and ":" in t:
                candidate = t.split(":")[-1].strip()
                candidate = sanitize_order_id(candidate)
                if is_valid_order_id(candidate):
                    order_id = candidate
        except Exception:
            order_id = None

        try:
            if order_id:
                # Mode enregistrement : Rouge vif + texte clair
                self._dot.configure(text_color="#ef4444")
                self.status_label.configure(text="REC", text_color="#ef4444")
                self.order_id_label.configure(text=f"📦 {order_id}", text_color="#fecaca")
            else:
                # Mode prêt : Gris + texte normal
                self._dot.configure(text_color="#9ca3af")
                self.status_label.configure(text="PRÊT", text_color="#d1d5db")
                self.order_id_label.configure(text="", text_color="#9ca3af")
        except Exception:
            return

    # --- Scan des produits : l'overlay s'agrandit, sans jamais prendre le focus ---------
    # (la douchette clavier tape dans TMO). Couleurs de docs/design/scan-produit/maquette.html.

    _TONES = {
        "bleu": ("#236CFF", "#ffffff"),
        "vert": ("#19b97a", "#05281c"),
        "rouge": ("#f0504a", "#ffffff"),
        "ambre": ("#f5a524", "#2a1c00"),
    }
    _ROW_STYLE = {
        "done": ("✓", "#0f3a2b", "#7be3b8"),
        "current": ("▶", "#12285c", "#ffffff"),
        "todo": ("·", "#262a33", "#d1d5db"),
    }
    _MAX_ROWS = 6

    def _check_panel(self) -> ctk.CTkFrame:
        frame = getattr(self, "_check_frame", None)
        if frame is None:
            frame = ctk.CTkFrame(self, fg_color="#1e2128")
            self._check_frame = frame
        for child in frame.winfo_children():
            child.destroy()
        frame.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        frame.grid_columnconfigure(0, weight=1)
        return frame

    def _resize(self, height: int) -> None:
        try:
            self.geometry(f"{460 if height > 70 else 200}x{height}+{self.winfo_x()}+{self.winfo_y()}")
        except Exception:
            pass

    def _verdict_banner(self, frame: ctk.CTkFrame, row: int, title: str, detail: str, tone: str) -> None:
        bg, fg = self._TONES.get(tone, self._TONES["bleu"])
        ctk.CTkLabel(
            frame, text=title, fg_color=bg, text_color=fg, corner_radius=8,
            font=("Arial", 22, "bold"), anchor="w", padx=12, height=44,
        ).grid(row=row, column=0, sticky="ew", padx=6, pady=(6, 0))
        if detail:
            ctk.CTkLabel(frame, text=_fit(detail, 52), text_color="#d1d5db", font=("Arial", 14), anchor="w").grid(
                row=row + 1, column=0, sticky="ew", padx=12, pady=(2, 0)
            )

    def show_check_message(self, order_id: str, text: str, tone: str) -> None:
        try:
            frame = self._check_panel()
            self._verdict_banner(frame, 0, text, f"Commande {order_id}", tone)
            self._resize(70 + 90)
        except Exception:
            return

    def show_check(self, order_id: str, done: int, total: int, rows: "list[Row]", verdict: "Verdict") -> None:
        try:
            frame = self._check_panel()
            ctk.CTkLabel(
                frame, text=f"{done}/{total} pièces", font=("Arial", 26, "bold"), anchor="w", text_color="#f4f5f7"
            ).grid(row=0, column=0, sticky="ew", padx=12, pady=(6, 2))
            current = next((i for i, r in enumerate(rows) if r.state == "current"), 0)
            start = max(0, current - self._MAX_ROWS + 1)  # l'article en cours reste toujours visible
            shown = rows[start : start + self._MAX_ROWS]
            for i, r in enumerate(shown, start=1):
                mark, bg, fg = self._ROW_STYLE.get(r.state, self._ROW_STYLE["todo"])
                text = f"{mark}  {_fit(r.name, 30)}" + (f"  ·  {r.size}" if r.size else "") + f"   {r.qty_text}"
                ctk.CTkLabel(
                    frame, text=text, fg_color=bg, text_color=fg, corner_radius=6,
                    font=("Arial", 15, "bold" if r.state == "current" else "normal"), anchor="w", padx=10, height=30,
                ).grid(row=i, column=0, sticky="ew", padx=6, pady=2)
            n = len(shown) + 1
            if len(rows) > len(shown):
                ctk.CTkLabel(frame, text=f"+ {len(rows) - len(shown)} autres articles", text_color="#a4abb8", anchor="w").grid(
                    row=n, column=0, sticky="ew", padx=12
                )
                n += 1
            detail = verdict.detail + (f"   {verdict.code}" if verdict.code and verdict.kind in ("not_in_order", "wrong_size") else "")
            self._verdict_banner(frame, n, verdict.title, detail, verdict.tone)
            ctk.CTkLabel(
                frame, text="Valider : article en cours   ·   Suivant : article suivant",
                text_color="#a4abb8", font=("Arial", 11), anchor="w",
            ).grid(row=n + 2, column=0, sticky="ew", padx=12, pady=(4, 6))
            extra = 1 if len(rows) > len(shown) else 0
            self._resize(70 + 50 + 34 * (len(shown) + extra) + 100 + 26)
        except Exception:
            return

    def hide_check(self) -> None:
        frame = getattr(self, "_check_frame", None)
        if frame is not None:
            try:
                frame.grid_remove()
            except Exception:
                pass
        self._resize(70)

    def set_qr_debug(self, text: str) -> None:
        return

    def _start_move(self, event) -> None:
        try:
            self._drag_start_x = int(event.x_root)
            self._drag_start_y = int(event.y_root)
            self._win_start_x = int(self.winfo_x())
            self._win_start_y = int(self.winfo_y())
        except Exception:
            return

    def _do_move(self, event) -> None:
        try:
            dx = int(event.x_root) - self._drag_start_x
            dy = int(event.y_root) - self._drag_start_y
            self.geometry(f"+{self._win_start_x + dx}+{self._win_start_y + dy}")
        except Exception:
            return

    def _set_clickthrough(self, enabled: bool) -> None:
        if os.name != "nt":
            return

        try:
            hwnd = int(self.winfo_id())
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            LWA_ALPHA = 0x00000002
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020

            GA_ROOT = 2
            root_hwnd = 0
            try:
                root_hwnd = int(ctypes.windll.user32.GetAncestor(hwnd, GA_ROOT) or 0)
            except Exception:
                root_hwnd = 0

            targets: list[int] = [hwnd]
            if root_hwnd and root_hwnd != hwnd:
                targets.append(root_hwnd)

            alpha = 235
            try:
                current_alpha = float(self.attributes("-alpha"))
                alpha = max(1, min(255, int(round(current_alpha * 255))))
            except Exception:
                alpha = 235

            for target in targets:
                ex_style = int(ctypes.windll.user32.GetWindowLongW(target, GWL_EXSTYLE))
                want_layered = True
                want_transparent = bool(enabled)

                has_layered = bool(ex_style & WS_EX_LAYERED)
                has_transparent = bool(ex_style & WS_EX_TRANSPARENT)
                needs_update = (has_layered != want_layered) or (has_transparent != want_transparent)
                if not needs_update and enabled == self._clickthrough_enabled:
                    continue

                new_style = int(ex_style) | WS_EX_LAYERED
                if enabled:
                    new_style |= WS_EX_TRANSPARENT
                else:
                    new_style &= ~WS_EX_TRANSPARENT

                try:
                    ctypes.windll.user32.SetWindowLongW(target, GWL_EXSTYLE, int(new_style))
                except Exception:
                    continue

                try:
                    ctypes.windll.user32.SetLayeredWindowAttributes(target, 0, int(alpha), LWA_ALPHA)
                except Exception:
                    pass
                try:
                    ctypes.windll.user32.SetWindowPos(
                        target,
                        0,
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE
                        | SWP_NOSIZE
                        | SWP_NOZORDER
                        | SWP_FRAMECHANGED
                        | SWP_NOACTIVATE,
                    )
                except Exception:
                    pass
            self._clickthrough_enabled = enabled
        except Exception:
            return

    def _clickthrough_loop(self) -> None:
        if os.name != "nt":
            return
        if not self.winfo_exists():
            return

        try:
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            x0 = int(self.winfo_rootx())
            y0 = int(self.winfo_rooty())
            w = int(self.winfo_width())
            h = int(self.winfo_height())

            inside = (x0 <= int(pt.x) <= (x0 + w)) and (y0 <= int(pt.y) <= (y0 + h))
            ctrl_down = bool(ctypes.windll.user32.GetAsyncKeyState(0x11) & 0x8000)

            self._set_clickthrough(enabled=not (inside and ctrl_down))
        except Exception:
            pass

        try:
            self.after(50, self._clickthrough_loop)
        except Exception:
            return


DMS_POPUP_COUNTDOWN_SECONDS = 60


class DeadManSwitchDialog(ctk.CTkToplevel):
    def __init__(
        self,
        parent: ctk.CTk,
        order_id: str,
        on_continue: Callable[[], None],
        on_stop: Callable[[], None],
    ) -> None:
        super().__init__(parent)

        self._on_continue = on_continue
        self._on_stop = on_stop
        self._remaining = DMS_POPUP_COUNTDOWN_SECONDS
        self._resolved = False
        self._countdown_after_id: str | None = None

        self.title("TMO - Enregistrement en cours")
        self.geometry("480x240")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._do_continue)

        try:
            self.attributes("-topmost", True)
        except Exception:
            pass

        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self,
            text=f"Enregistrement en cours : {order_id}",
            font=("Arial", 16, "bold"),
        ).grid(row=0, column=0, padx=24, pady=(24, 8))

        ctk.CTkLabel(
            self,
            text="Êtes-vous toujours là ?",
            font=("Arial", 14),
        ).grid(row=1, column=0, padx=24, pady=(0, 8))

        self._countdown_label = ctk.CTkLabel(
            self,
            text=self._countdown_text(),
            font=("Arial", 13),
            text_color="#f59e0b",
        )
        self._countdown_label.grid(row=2, column=0, padx=24, pady=(0, 16))

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.grid(row=3, column=0, padx=24, pady=(0, 24))

        ctk.CTkButton(
            btn_frame,
            text="Je suis là",
            fg_color="#15803d",
            hover_color="#166534",
            width=160,
            height=40,
            font=("Arial", 14, "bold"),
            command=self._do_continue,
        ).grid(row=0, column=0, padx=(0, 12))

        ctk.CTkButton(
            btn_frame,
            text="Arrêter",
            fg_color="#b91c1c",
            hover_color="#991b1b",
            width=160,
            height=40,
            font=("Arial", 14, "bold"),
            command=self._do_stop,
        ).grid(row=0, column=1)

        self._beep()
        self._force_focus()
        self._tick()

    def _countdown_text(self) -> str:
        return f"Arrêt automatique dans {self._remaining}s"

    def _tick(self) -> None:
        if self._resolved:
            return
        if not self.winfo_exists():
            return

        if self._remaining <= 0:
            self._do_stop()
            return

        self._countdown_label.configure(text=self._countdown_text())

        if self._remaining <= 10:
            self._countdown_label.configure(text_color="#ef4444")
            self._beep()

        self._remaining -= 1
        self._countdown_after_id = self.after(1000, self._tick)

    def _do_continue(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        if self._countdown_after_id is not None:
            try:
                self.after_cancel(self._countdown_after_id)
            except Exception:
                pass
        self._on_continue()
        self.destroy()

    def _do_stop(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        if self._countdown_after_id is not None:
            try:
                self.after_cancel(self._countdown_after_id)
            except Exception:
                pass
        self._on_stop()
        self.destroy()

    def _beep(self) -> None:
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            try:
                print("\a", end="", flush=True)
            except Exception:
                pass

    def _force_focus(self) -> None:
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass

        if os.name == "nt":
            try:
                hwnd = int(self.winfo_id())
                GA_ROOT = 2
                root_hwnd = ctypes.windll.user32.GetAncestor(hwnd, GA_ROOT)
                target = root_hwnd if root_hwnd else hwnd

                SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001
                ctypes.windll.user32.SystemParametersInfoW(
                    SPI_SETFOREGROUNDLOCKTIMEOUT, 0, 0, 0
                )
                ctypes.windll.user32.SetForegroundWindow(target)

                FLASHW_ALL = 0x00000003
                FLASHW_TIMERNOFG = 0x0000000C

                class FLASHWINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", ctypes.c_uint),
                        ("hwnd", ctypes.c_void_p),
                        ("dwFlags", ctypes.c_uint),
                        ("uCount", ctypes.c_uint),
                        ("dwTimeout", ctypes.c_uint),
                    ]

                finfo = FLASHWINFO()
                finfo.cbSize = ctypes.sizeof(FLASHWINFO)
                finfo.hwnd = target
                finfo.dwFlags = FLASHW_ALL | FLASHW_TIMERNOFG
                finfo.uCount = 5
                finfo.dwTimeout = 0
                ctypes.windll.user32.FlashWindowEx(ctypes.byref(finfo))
            except Exception:
                pass


UPDATE_CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000


def _fit(text: str, limit: int) -> str:
    """Coupe un libellé trop long pour l'overlay (460 px) au lieu de le laisser déborder."""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _beep_for(tone: str) -> None:
    """Bip court pour un OK, long et grave pour un refus (Windows seulement, sans bloquer)."""
    if os.name != "nt":
        return
    freq, ms = {"vert": (1760, 70), "rouge": (440, 400)}.get(tone, (880, 150))

    def _play() -> None:
        try:
            import winsound

            winsound.Beep(freq, ms)
        except Exception:
            pass

    threading.Thread(target=_play, name="tmo_beep", daemon=True).start()


class TmoApp(ctk.CTk):
    def __init__(self, recorder: Recorder, config: AppConfig) -> None:
        super().__init__()

        self.recorder = recorder
        self.config = config
        self.site_url = config.site_url.strip() or None

        self.title("TMO (SIMULATION, labo)" if simulation_mode() else "TMO")
        # Simulateur : TMO en bas à gauche, la table de préparation virtuelle à droite.
        self.geometry("460x500+20+470" if simulation_mode() else "1024x720")
        self.after(150, self._bring_to_front)

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.video_label = ctk.CTkLabel(self, text="")
        self.video_label.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)

        bottom = ctk.CTkFrame(self)
        bottom.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))
        bottom.grid_columnconfigure(0, weight=1)
        bottom.grid_columnconfigure(1, weight=0)
        bottom.grid_columnconfigure(2, weight=0)

        self.status_label = ctk.CTkLabel(bottom, text="", anchor="w")
        self.status_label.grid(
            row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(12, 6)
        )

        self.config_button = ctk.CTkButton(
            bottom,
            text="CONFIG",
            width=90,
            command=self._on_config_clicked,
        )
        self.config_button.grid(row=0, column=2, sticky="e", padx=12, pady=(12, 6))

        self.qr_debug_label = ctk.CTkLabel(bottom, text="", anchor="w")
        self.qr_debug_label.grid(row=1, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 6))

        self.manual_entry = ctk.CTkEntry(
            bottom,
            placeholder_text="ID commande",
        )
        self.manual_entry.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 12))
        self.manual_entry.bind("<Return>", lambda _e: self._on_start_clicked())

        self.start_button = ctk.CTkButton(
            bottom,
            text="START",
            fg_color="#15803d",
            hover_color="#166534",
            width=90,
            command=self._on_start_clicked,
        )
        self.start_button.grid(row=2, column=1, sticky="e", padx=(0, 12), pady=(0, 12))

        self.stop_button = ctk.CTkButton(
            bottom,
            text="STOP",
            fg_color="#b91c1c",
            hover_color="#991b1b",
            width=90,
            command=self._on_stop_clicked,
        )
        self.stop_button.grid(row=2, column=2, sticky="e", padx=12, pady=(0, 12))

        self.disk_label = ctk.CTkLabel(bottom, text="", anchor="w")
        self.disk_label.grid(row=3, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 12))

        # Mise à jour automatique : bouton affiché seulement quand l'installateur est prêt
        # (pas de fenêtre : elle volerait le focus de la douchette clavier).
        self.update_label = ctk.CTkLabel(bottom, text="", anchor="w", text_color="#9ca3af")
        self.update_button = ctk.CTkButton(
            bottom, text="Installer", width=90, command=self._on_install_update_clicked
        )
        self._update_events: queue.Queue[tuple[str | None, str]] = queue.Queue()
        self._update_installer: str | None = None
        self._update_silent: bool = True  # à la fermeture : sans assistant

        # Voyant de la vidéo à la demande (texte seul, couleur selon l'état)
        self.video_label = ctk.CTkLabel(bottom, text="", anchor="w", text_color="#9ca3af")
        self.video_label.grid(row=5, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 12))
        self._video_events: queue.Queue[Callable[[], None]] = queue.Queue()
        self._pairing = False
        # Avertissement de la 2e caméra (débranchée) : la 1re continue de filmer.
        self.camera2_label = ctk.CTkLabel(bottom, text="", anchor="w", text_color="#f59e0b")
        self.camera2_label.grid(row=6, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 12))
        self._video_jobs = VideoJobs(
            cameras=lambda: 2 if self.recorder.camera2 is not None else 1,
            link_factory=self._make_site_link,
            output_dir=lambda: self.recorder.output_dir,
            app_version=__version__,
            state_path=log_path().with_name("video_jobs.json"),
            work_dir=Path(tempfile.gettempdir()) / "tmo-upload",
            notify=lambda level, text: self._video_events.put(lambda: self._set_video_status(level, text)),
        )

        self._photo: CTkImage | None = None
        self._config_window: ConfigWindow | None = None
        self._disk_check_after_id: str | None = None
        self._overlay_window: OverlayWindow | None = None
        self._closing: bool = False
        self._dms_dialog: DeadManSwitchDialog | None = None
        self._dms_last_reset: float = 0.0
        self._serial_scanner: SerialScanner | None = None
        self._start_serial_scanner(config)

        # Scan des produits (docs/design/scan-produit) : actif si le poste est associé au site.
        self._check: OrderCheck | None = None
        self._check_events: queue.Queue[tuple[str, list | str | None]] = queue.Queue()
        self._check_after_id: str | None = None
        self._hotkeys = hotkeys.GlobalHotkeys()
        self._hotkeys_started = False
        self._start_hotkeys()
        if os.name != "nt":
            # Hors Windows (simulation sur Mac) : pas de RegisterHotKey, touches de la fenêtre TMO.
            for action, keys in ((hotkeys.ACTION_VALIDATE, "V"), (hotkeys.ACTION_NEXT, "S")):
                for key in (keys, keys.lower()):
                    self.bind_all(f"<Control-Shift-KeyPress-{key}>", lambda _e, a=action: self._hotkeys.actions.put(a))

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._set_status(self._ready_status_text())
        self._set_qr_debug("")
        self._update_disk_label()
        self._schedule_disk_check()

        try:
            self._overlay_window = OverlayWindow(
                parent=self,
                on_start=lambda raw: self._start_from_raw(raw, source="overlay"),
                on_stop=self._on_stop_clicked,
            )
            self._overlay_window.set_status(self.status_label.cget("text"))
        except Exception:
            self._overlay_window = None

        self._sim_table = self._open_sim_table()

        self.after(10, self._update_frame)
        self.after(100, self._poll_events)
        self.after(400, self._refocus_scanner_entry)
        self.after(20, self._poll_serial_scanner)
        if getattr(sys, "frozen", False):  # pas en développement (python main.py)
            self.after(5000, self._auto_update_check)
        self.after(3000, self._video_jobs.start)

    def _set_status(self, text: str) -> None:
        self.status_label.configure(text=text)
        if self._overlay_window is not None and self._overlay_window.winfo_exists():
            try:
                self._overlay_window.set_status(text)
            except Exception:
                pass

    def _set_qr_debug(self, text: str) -> None:
        self.qr_debug_label.configure(text=text)
        if self._overlay_window is not None and self._overlay_window.winfo_exists():
            try:
                self._overlay_window.set_qr_debug(text)
            except Exception:
                pass

    def _bring_to_front(self) -> None:
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def _update_disk_label(self) -> None:
        free = disk_free_bytes(self.recorder.output_dir)
        if free is None:
            self.disk_label.configure(text="Disque: inconnu")
            return

        text = f"Disque: {format_bytes(free)} libres"
        color: str | None
        if free < DISK_CRIT_FREE_BYTES:
            color = "#ef4444"
        elif free < DISK_WARN_FREE_BYTES:
            color = "#f59e0b"
        else:
            color = None

        if color is None:
            self.disk_label.configure(text=text)
        else:
            self.disk_label.configure(text=text, text_color=color)

    def _schedule_disk_check(self) -> None:
        if self._disk_check_after_id is not None:
            try:
                self.after_cancel(self._disk_check_after_id)
            except Exception:
                pass
            self._disk_check_after_id = None

        self._disk_check_after_id = self.after(5000, self._on_disk_check_timer)

    def _on_disk_check_timer(self) -> None:
        self._update_disk_label()
        self._disk_check_after_id = self.after(5000, self._on_disk_check_timer)

    def _update_frame(self) -> None:
        if self._closing:
            return

        frame = self.recorder.get_latest_raw_frame()
        if frame is not None:
            try:
                # Downscale first, then draw overlays on the small frame: cheaper
                # than compositing at capture resolution, and off the QR-scan path.
                resized = cv2.resize(frame, (DISPLAY_WIDTH, DISPLAY_HEIGHT))
                resized = self.recorder.decorate_display_frame(resized)
                rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
                img = Image.fromarray(rgb)
                self._photo = CTkImage(light_image=img, dark_image=img, size=(DISPLAY_WIDTH, DISPLAY_HEIGHT))
                self.video_label.configure(image=self._photo)
            except Exception:
                pass

        if not self._closing:
            self.after(33, self._update_frame)  # ~30fps display refresh

    def _poll_events(self) -> None:
        if self._closing:
            return

        try:
            while True:
                ev = self.recorder.events.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass

        try:
            self._on_update_result(*self._update_events.get_nowait())
        except queue.Empty:
            pass

        try:
            while True:
                self._video_events.get_nowait()()
        except queue.Empty:
            pass

        self._poll_product_check()

        self._check_dead_man_switch()

        if not self._closing:
            self.after(20, self._poll_events)  # 20ms for faster event response

    def _handle_event(self, ev: RecorderEvent) -> None:
        if ev.type == "recording_started" and ev.order_id:
            self._video_jobs.notify_recording(True)  # le travail vidéo s'arrête tout de suite
            self._dms_last_reset = time.time()
            self._dismiss_dms_dialog()
            self._set_status(f"Enregistrement en cours : {ev.order_id}")
            self.update_idletasks()
            self._open_order_modal(ev.order_id, ev.carrier_code)
            self._start_product_check(ev.order_id)

        elif ev.type == "recording_stopped" and ev.order_id:
            self._video_jobs.notify_recording(False)
            self._dismiss_dms_dialog()
            self._end_product_check()
            self._set_status(self._ready_status_text())

        elif ev.type == "error":
            msg = ev.message or "unknown"
            log.error("recorder_error message=%s", msg)
            # Un enregistrement en cours reste prioritaire dans le statut affiché
            # (voir CLAUDE.md) : une erreur caméra intermittente ne doit pas
            # masquer le statut "Enregistrement en cours" (l'erreur reste
            # consultable dans tmo.log).
            if self.recorder.is_recording:
                return
            if ev.message:
                self._set_status(f"Erreur : {ev.message}")
            else:
                self._set_status("Erreur")

        elif ev.type == "camera2":
            self.camera2_label.configure(
                text="" if ev.message == "back" else "Caméra 2 débranchée : la caméra 1 continue de filmer"
            )

        elif ev.type == "qr_detected":
            raw = (ev.message or "").strip()
            if not raw:
                return
            if raw.upper().startswith(PAIR_QR_PREFIX):
                self._pair_station(raw)
                return
            if ev.order_id:
                self._set_qr_debug(f"QR: {raw} -> {ev.order_id}")
            else:
                self._set_qr_debug(f"QR: {raw} (invalide)")

    def _ready_status_text(self) -> str:
        if self.config.input_mode == "external_scanner_keyboard":
            return "Prêt : douchette clavier, caméra qui filme"
        if self.config.input_mode == "external_scanner_serial":
            if self._serial_scanner is not None:
                return f"Prêt (douchette série sur {self.config.scanner_serial_port})"
            return "Prêt (douchette série — port non connecté)"
        if not self.recorder.qr_available:
            return "Prêt (QR indisponible)"
        backend = self.recorder.qr_backend
        if backend:
            return f"Prêt (QR: {backend})"
        return "Prêt"


    def _restore_recording_status(self) -> None:
        order_id = self.recorder.recording_order_id
        if order_id:
            self._set_status(f"Enregistrement en cours : {order_id}")
        else:
            self._set_status(self._ready_status_text())

    def _check_dead_man_switch(self) -> None:
        if not self.recorder.is_recording:
            return

        max_minutes = self.config.max_recording_minutes
        if max_minutes <= 0:
            return

        if self._dms_dialog is not None:
            return

        elapsed = time.time() - self._dms_last_reset
        if elapsed < max_minutes * 60:
            return

        order_id = self.recorder.recording_order_id or "?"
        self._dms_dialog = DeadManSwitchDialog(
            parent=self,
            order_id=order_id,
            on_continue=self._dms_on_continue,
            on_stop=self._dms_on_stop,
        )

    def _dms_on_continue(self) -> None:
        self._dms_last_reset = time.time()
        self._dms_dialog = None

    def _dms_on_stop(self) -> None:
        self._dms_dialog = None
        self.recorder.stop_recording(wait=False, reason="dms")

    def _dismiss_dms_dialog(self) -> None:
        if self._dms_dialog is not None:
            try:
                self._dms_dialog._resolved = True
                self._dms_dialog.destroy()
            except Exception:
                pass
            self._dms_dialog = None

    def _start_from_raw(self, raw: str, source: str = "scan_keyboard") -> None:
        raw = str(raw or "").strip()
        if raw.upper().startswith(PAIR_QR_PREFIX):
            self._pair_station(raw)
            return
        parsed = parse_qr_value(raw)
        # Pendant une préparation contrôlée, un code d'article (8 à 14 chiffres, sans
        # préfixe ticket) est un scan produit : jamais une nouvelle commande ni la boîte
        # « Code sans préfixe ».
        if parsed is None and self.recorder.is_recording and self._product_check_enabled() and is_product_code(raw):
            self._on_product_scan(raw)
            return
        if parsed is not None:
            safe_id, carrier_code = parsed
        else:
            # Saisie manuelle d'un ID nu, sans préfixe "Tk-"/"TK2:".
            safe_id = sanitize_order_id(raw)
            carrier_code = None
            if not is_valid_order_id(safe_id):
                self._set_status("ID commande invalide")
                return
            # Un code sans le préfixe du contrat ticket (voir
            # TicketPrinter/schema/ticket-qr-contract.md) peut être un scan
            # accidentel (code-barres produit, QR de test) qui tombe par
            # coïncidence dans la plage de longueur d'un ID commande valide —
            # on demande confirmation avant de déclencher l'enregistrement.
            if not messagebox.askyesno(
                "Code sans préfixe \"Tk-\"",
                f"Le code \"{raw}\" ne porte pas le préfixe attendu d'un ticket TMO.\n\n"
                f"Démarrer quand même l'enregistrement pour la commande \"{safe_id}\" ?",
            ):
                self._set_status(self._ready_status_text())
                return

        current = self.recorder.recording_order_id
        if current == safe_id:
            return

        if current is not None:
            self.recorder.stop_recording(wait=False, reason=source)

        self.recorder.start_recording(safe_id, carrier_code=carrier_code, source=source)

    def _on_start_clicked(self) -> None:
        raw = self.manual_entry.get()
        if not raw.strip():
            # Ignoré : évite qu'un terminateur CR+LF de douchette USB (2 touches,
            # la 2e arrivant sur un champ déjà vidé) écrase le statut valide par
            # "ID commande invalide".
            return
        self._start_from_raw(raw)
        try:
            self.manual_entry.delete(0, "end")
        except Exception:
            pass

    def _refocus_scanner_entry(self) -> None:
        if not self._closing:
            try:
                if self.config.input_mode == "external_scanner_keyboard":
                    current = self.focus_get()
                    if current in (None, self.manual_entry):
                        self.manual_entry.focus_set()
            except Exception:
                pass
            self.after(400, self._refocus_scanner_entry)

    def _start_serial_scanner(self, config: AppConfig) -> None:
        self._stop_serial_scanner()
        if config.input_mode != "external_scanner_serial" or not config.scanner_serial_port:
            return
        try:
            self._serial_scanner = SerialScanner(config.scanner_serial_port, config.scanner_serial_baud)
            self._serial_scanner.start()
        except Exception as e:
            log.error("serial_scanner_start_failed error=%s", e)
            self._serial_scanner = None

    def _stop_serial_scanner(self) -> None:
        if self._serial_scanner is not None:
            try:
                self._serial_scanner.stop()
            except Exception:
                pass
            self._serial_scanner = None

    def _poll_serial_scanner(self) -> None:
        if self._closing:
            return

        scanner = self._serial_scanner
        if scanner is not None:
            try:
                while True:
                    raw = scanner.lines.get_nowait()
                    if raw:
                        self._start_from_raw(raw, source="scan_serial")
            except queue.Empty:
                pass

        self.after(20, self._poll_serial_scanner)

    # --- Scan des produits (docs/design/scan-produit) -----------------------------
    # Informe sans bloquer : une panne du site affiche « Contrôle indisponible »,
    # la vidéo et l'impression continuent comme avant.

    def _open_sim_table(self):
        """Simulateur Mac seulement (TMO_SIMULATION=1 et scénario fourni par le lanceur)."""
        path = os.environ.get("TMO_SIM_SCENARIO", "")
        if not simulation_mode() or not path:
            return None
        try:
            from core.sim_table import SimTable, load_scenario

            return SimTable(
                self,
                load_scenario(path),
                scan=self._start_from_raw,
                action=self._hotkeys.actions.put,
                recording_order=lambda: self.recorder.recording_order_id,
                site_url=self.site_url or "",
            )
        except Exception as e:
            log.error("sim_table_failed error=%s", e)
            return None

    def _product_check_enabled(self) -> bool:
        return bool(self.site_url and self.config.video_key_id and self.config.video_key_protected)

    def _start_hotkeys(self) -> None:
        if self._hotkeys_started or not self._product_check_enabled():
            return
        self._hotkeys_started = self._hotkeys.start()

    def _start_product_check(self, order_id: str) -> None:
        self._check = None
        if not self._product_check_enabled() or self._overlay_window is None:
            return
        self._overlay_window.show_check_message(order_id, "Chargement des articles…", "bleu")
        if self._sim_table is not None:
            self._sim_table.on_message("Chargement des articles…", "bleu")
        link = self._make_site_link()

        def _load() -> None:
            self._check_events.put((order_id, site_client.fetch_lines(link, order_id)))

        threading.Thread(target=_load, name="tmo_product_check", daemon=True).start()

    def _end_product_check(self) -> None:
        self._check = None
        if self._check_after_id is not None:
            try:
                self.after_cancel(self._check_after_id)
            except Exception:
                pass
            self._check_after_id = None
        if self._overlay_window is not None:
            self._overlay_window.hide_check()

    def _poll_product_check(self) -> None:
        try:
            while True:
                order_id, lines = self._check_events.get_nowait()
                if order_id != self.recorder.recording_order_id or self._overlay_window is None:
                    continue  # réponse d'une commande déjà quittée
                if lines == site_client.OFF:
                    self._overlay_window.hide_check()
                    continue
                if not isinstance(lines, list):
                    self._overlay_window.show_check_message(order_id, "Contrôle indisponible", "ambre")
                    if self._sim_table is not None:
                        self._sim_table.on_message("Contrôle indisponible", "ambre")
                    continue
                self._check = OrderCheck(order_id, lines)
                self._show_check(self._check.prompt())
        except queue.Empty:
            pass

        try:
            while True:
                action = self._hotkeys.actions.get_nowait()
                if self._check is not None:
                    verdict = hotkeys.dispatch(action, self._check)
                    if verdict is not None:
                        self._show_check(verdict)
        except queue.Empty:
            pass

    def _on_product_scan(self, raw: str) -> None:
        if self._check is None:
            log.info("product_scan_ignored reason=no_check code=%s", raw)
            return
        self._show_check(self._check.scan(raw))

    def _show_check(self, verdict: Verdict) -> None:
        check = self._check
        if check is None or self._overlay_window is None:
            return
        if verdict.result:
            event = verdict.trace()
            log.info(
                "product_check order_id=%s line_id=%s verdict=%s code=%s qty=%s",
                check.order_id, event["line_id"], event["verdict"], event["code"], event["qty"],
            )
            link, order_id = self._make_site_link(), check.order_id
            threading.Thread(
                target=lambda: site_client.post_trace(link, order_id, event),
                name="tmo_product_trace", daemon=True,
            ).start()
            _beep_for(verdict.tone)
        self._overlay_window.show_check(check.order_id, check.pieces_done, check.pieces_total, check.rows(), verdict)
        if self._sim_table is not None:
            self._sim_table.on_verdict(check.order_id, verdict.title, verdict.tone, bool(verdict.result), verdict.detail)
        if self._check_after_id is not None:
            try:
                self.after_cancel(self._check_after_id)
            except Exception:
                pass
            self._check_after_id = None
        # Un OK s'efface vers l'article suivant ; un rouge ou un orange reste jusqu'au geste suivant.
        if verdict.result and verdict.tone == "vert" and not check.complete:
            self._check_after_id = self.after(1500, self._show_check_prompt)

    def _show_check_prompt(self) -> None:
        self._check_after_id = None
        if self._check is not None:
            self._show_check(self._check.prompt())

    def _on_config_clicked(self) -> None:
        if self._config_window is not None and self._config_window.winfo_exists():
            try:
                self._config_window.lift()
                self._config_window.focus_force()
            except Exception:
                self._config_window.focus()
            return

        self._config_window = ConfigWindow(
            parent=self,
            config=self.config,
            on_apply=self._apply_config,
            recorder=self.recorder,
            on_pair=self._pair_station,
        )
        try:
            self._config_window.lift()
            self._config_window.focus_force()
        except Exception:
            self._config_window.focus()

    def _apply_config(self, cfg: AppConfig) -> None:
        previous = self.config
        # La clé du poste ne se règle pas ici (association) : toujours celle en mémoire.
        cfg.video_key_id = previous.video_key_id
        cfg.video_key_protected = previous.video_key_protected
        save_config(cfg)

        self.config = cfg
        self.site_url = cfg.site_url.strip() or None

        output_dir = resolve_output_dir(cfg)
        ensure_dir(output_dir)
        clean_old_videos(output_dir=output_dir, retention_days=cfg.retention_days)

        camera_changed = (
            cfg.camera_index != previous.camera_index
            or cfg.camera_flip != previous.camera_flip
            or cfg.camera_height != previous.camera_height
        )
        camera2_changed = (cfg.camera2_index, cfg.camera2_height) != (previous.camera2_index, previous.camera2_height)

        scan_enabled = cfg.input_mode == "camera"

        serial_changed = (
            cfg.input_mode != previous.input_mode
            or cfg.scanner_serial_port != previous.scanner_serial_port
            or cfg.scanner_serial_baud != previous.scanner_serial_baud
        )
        if serial_changed:
            self._start_serial_scanner(cfg)

        if camera_changed:
            # Camera index/flip changed → full restart required.
            try:
                self.recorder.stop(reason="config")
            except Exception:
                pass

            self.recorder = Recorder(
                camera_index=cfg.camera_index,
                camera_flip=cfg.camera_flip,
                output_dir=output_dir,
                scan_roi_percent=cfg.scan_roi_percent,
                qr_brightness=cfg.qr_brightness,
                qr_contrast=cfg.qr_contrast,
                scan_enabled=scan_enabled,
                camera_height=cfg.camera_height,
                camera2_index=cfg.camera2_index,
                camera2_height=cfg.camera2_height,
            )
            self.recorder.start()
            self.camera2_label.configure(text="")
        else:
            if camera2_changed:  # la 1re caméra n'est pas rouverte
                self.recorder.set_camera2(cfg.camera2_index, cfg.camera2_height)
                self.camera2_label.configure(text="")
            # Only QR/ROI/output changed → apply live, no camera re-open.
            self.recorder.apply_settings(
                output_dir=output_dir,
                scan_roi_percent=cfg.scan_roi_percent,
                qr_brightness=cfg.qr_brightness,
                qr_contrast=cfg.qr_contrast,
                scan_enabled=scan_enabled,
            )
        try:
            if cfg.input_mode == "external_scanner_keyboard":
                placeholder = "Scannez (douchette clavier) ou saisissez l'ID commande"
            elif cfg.input_mode == "external_scanner_serial":
                placeholder = "Scannez avec la douchette série — ID commande"
            else:
                placeholder = "ID commande"
            self.manual_entry.configure(placeholder_text=placeholder)
        except Exception:
            pass
        self._set_status(self._ready_status_text())
        self._update_disk_label()
        self._video_jobs.reset()
        self._start_hotkeys()

    def _set_video_status(self, level: str, text: str) -> None:
        colors = {"ok": "#10b981", "info": "#9ca3af", "warn": "#f59e0b", "error": "#ef4444"}
        self.video_label.configure(text=text, text_color=colors.get(level, "#9ca3af"))

    def _make_site_link(self) -> SiteLink | None:
        """Appelé par le thread vidéo. None : poste pas (ou plus) associé."""
        cfg = self.config
        if not cfg.video_key_id or not cfg.video_key_protected:
            return None
        try:
            secret_hex = unprotect_secret(cfg.video_key_protected)
        except (ValueError, OSError) as e:
            log.error("video_key_unreadable error=%s", e)
            return None
        return SiteLink(cfg.site_url, cfg.video_key_id, secret_hex, __version__, dev=_video_dev_mode())

    def _pair_station(self, raw: str) -> None:
        code = normalize_pair_code(raw)
        if code is None:
            self._set_video_status("warn", "Vidéo : code d'association invalide")
            return
        if self._pairing:
            return
        self._pairing = True
        self._set_video_status("info", "Vidéo : association en cours…")
        site_url = self.config.site_url

        def _work() -> None:
            try:
                key_id, secret_hex, _poll = pair(
                    site_url, code, socket.gethostname(), __version__, dev=_video_dev_mode()
                )
                protected = protect_secret(secret_hex)
                self._video_events.put(lambda: self._on_paired(key_id, protected))
            except SiteError as e:
                log.warning("video_pair_failed kind=%s status=%s code=%s", e.kind, e.status, e.code)
                if e.code == "https_required":
                    text = "Vidéo : le site exige une adresse https://"
                elif e.status in (400, 403):
                    text = "Vidéo : code refusé ou expiré"
                elif e.kind == "config":
                    text = f"Vidéo : {e}"
                else:
                    text = "Vidéo : association impossible, site injoignable"
                self._video_events.put(lambda: self._on_pair_failed(text))
            except Exception as e:
                log.error("video_pair_failed error=%s", e)
                self._video_events.put(lambda: self._on_pair_failed("Vidéo : association impossible"))

        threading.Thread(target=_work, name="tmo_video_pair", daemon=True).start()

    def _on_paired(self, key_id: str, protected: str) -> None:
        self._pairing = False
        self.config.video_key_id = key_id
        self.config.video_key_protected = protected
        try:
            save_config(self.config)
        except OSError as e:
            log.error("video_pair_save_failed error=%s", e)
        log.info("video_paired key_id=%s", key_id)
        self._set_video_status("ok", "Vidéo : poste associé au site")
        self._video_jobs.reset()

    def _on_pair_failed(self, text: str) -> None:
        self._pairing = False
        self._set_video_status("warn", text)

    def _auto_update_check(self) -> None:
        """Au lancement puis une fois par jour, tant qu'aucune mise à jour n'attend."""
        if self._closing or self._update_installer:
            return
        self.after(UPDATE_CHECK_INTERVAL_MS, self._auto_update_check)
        threading.Thread(
            target=lambda: self._update_events.put(
                prepare_update(__version__, notify=lambda m: self._update_events.put((None, m)))
            ),
            name="tmo_auto_update",
            daemon=True,
        ).start()

    def _on_update_result(self, installer_path: str | None, message: str) -> None:
        if installer_path:
            self._update_installer = installer_path
            self.update_button.grid(row=4, column=2, sticky="e", padx=12, pady=(0, 12))
        self.update_label.configure(
            text=message, text_color="#10b981" if installer_path else "#9ca3af"
        )
        if message:
            self.update_label.grid(row=4, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 12))
        else:
            self.update_label.grid_remove()

    def _on_install_update_clicked(self) -> None:
        if self.recorder.is_recording:
            self.update_label.configure(text="Préparation en cours : installation à la fermeture")
            return
        self._update_silent = False  # assistant normal, TMO relancé à la fin
        self._on_close()

    def _on_stop_clicked(self) -> None:
        self.recorder.stop_recording(wait=False, reason="stop_button")

    def _on_close(self) -> None:
        self._closing = True
        self._video_jobs.stop()
        try:
            if self._disk_check_after_id is not None:
                try:
                    self.after_cancel(self._disk_check_after_id)
                except Exception:
                    pass
            self.recorder.stop()
            self._stop_serial_scanner()
            self._hotkeys.stop()
            # Enregistrement arrêté : jamais d'installation pendant une préparation.
            if self._update_installer:
                ok, error = run_installer(self._update_installer, silent=self._update_silent)
                if not ok:
                    log.error("update_install_failed error=%s", error)
        finally:
            self.destroy()

    def _open_order_modal(self, order_id: str, carrier_code: str | None = None) -> None:
        base = (self.site_url or "").strip()
        if not base:
            self._set_qr_debug("URL du site non configurée")
            return
        # order_id est déjà nettoyé à [A-Za-z0-9_-] ; carrier_code vient de la
        # table canonique (TicketPrinter/schema/ticket-qr-contract.md) — sûrs
        # à interpoler tels quels.
        # tmoTab=1 : marqueur permettant à l'extension Chrome de reconnaître
        # l'onglet comme ouvert par TMO même après que le plugin a retiré
        # orderCheck de l'URL (après impression de l'étiquette).
        url = f"{base.rstrip('/')}/wp-admin/admin.php?page=wc-better-management&orderCheck={order_id}&tmoTab=1"
        if carrier_code:
            url += f"&carrierCode={carrier_code}"

        def _open_browser() -> None:
            try:
                chrome_path = _get_chrome_path()  # Use cached path for performance
                if simulation_mode() and sys.platform == "darwin":
                    # Simulateur Mac : page ouverte derrière TMO, la « douchette » (clavier) garde le focus.
                    subprocess.Popen(["open", "-g", url])
                elif chrome_path:
                    # Launch Chrome directly — no per-call webbrowser.register.
                    # Opens a new tab in the running instance if one exists.
                    subprocess.Popen([chrome_path, url])
                else:
                    webbrowser.open_new_tab(url)
            except Exception:
                self.after(0, lambda: self._set_qr_debug(f"Ouverture navigateur échouée pour {url}"))

        threading.Thread(target=_open_browser, name="tmo_browser", daemon=True).start()


def _video_dev_mode() -> bool:
    """Labo : http://localhost:81xx accepté seulement avec TMO_VIDEO_DEV=1 (jamais par config.json)."""
    return os.environ.get("TMO_VIDEO_DEV") == "1"


def _show_config_error_notice(parent: ctk.CTk, message: str) -> None:
    """Show a dialog when config.json is corrupted and defaults were used."""
    dialog = ctk.CTkToplevel(parent)
    dialog.title("Erreur de configuration")
    dialog.geometry("480x220")
    dialog.resizable(False, False)
    dialog.grab_set()

    try:
        dialog.attributes("-topmost", True)
    except Exception:
        pass

    dialog.grid_columnconfigure(0, weight=1)

    ctk.CTkLabel(
        dialog,
        text="⚠️ Fichier de configuration corrompu",
        font=("Arial", 16, "bold"),
    ).grid(row=0, column=0, padx=20, pady=(20, 10))

    ctk.CTkLabel(
        dialog,
        text=message,
        justify="left",
        wraplength=440,
    ).grid(row=1, column=0, padx=20, pady=10)

    ctk.CTkButton(
        dialog,
        text="Compris",
        command=dialog.destroy,
    ).grid(row=2, column=0, padx=20, pady=(10, 20))

    dialog.lift()


def main() -> None:
    setup_logging(log_path())

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")

    set_last_run_version(__version__)

    log.info("app_started version=%s", __version__)

    cfg, config_error = load_config()
    output_dir = resolve_output_dir(cfg)

    ensure_dir(output_dir)
    clean_old_videos(output_dir=output_dir, retention_days=cfg.retention_days)

    recorder = Recorder(
        camera_index=cfg.camera_index,
        camera_flip=cfg.camera_flip,
        output_dir=output_dir,
        scan_roi_percent=cfg.scan_roi_percent,
        qr_brightness=cfg.qr_brightness,
        qr_contrast=cfg.qr_contrast,
        scan_enabled=cfg.input_mode == "camera",
        camera_height=cfg.camera_height,
        camera2_index=cfg.camera2_index,
        camera2_height=cfg.camera2_height,
    )
    recorder.start()

    app = TmoApp(recorder=recorder, config=cfg)

    # Show config error notice if config.json was corrupted
    if config_error:
        log.warning("config_corrupted: %s", config_error)
        app.after(300, lambda: _show_config_error_notice(app, config_error))

    app.mainloop()
    log.info("app_stopped")


def smoke_test() -> None:
    """Vérifie que tous les imports critiques fonctionnent dans l'EXE bundlé.

    Appelé via --smoke-test dans la CI après le build PyInstaller.
    Quitte avec code 0 si tout va bien, 1 sinon.
    """
    failures: list[str] = []

    checks = [
        ("numpy", "import numpy; numpy.array([1, 2, 3])"),
        ("numpy._core._exceptions", "import numpy._core._exceptions"),
        ("numpy._core.multiarray", "import numpy._core.multiarray"),
        ("cv2", "import cv2"),
        ("PIL", "from PIL import Image"),
        ("customtkinter", "import customtkinter"),
        ("pyzbar", "from pyzbar.pyzbar import decode"),
        ("requests", "import requests"),
        (
            "cryptography.ed25519",
            "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; "
            "Ed25519PrivateKey.generate().sign(b'x')",
        ),
    ]

    for name, stmt in checks:
        try:
            exec(stmt)  # noqa: S102
        except Exception as exc:
            failures.append(f"  FAIL {name}: {exc}")

    if failures:
        print("smoke-test FAILED:")
        for f in failures:
            print(f)
        sys.exit(1)

    print(f"smoke-test OK — {len(checks)} imports verified")
    sys.exit(0)


if __name__ == "__main__":
    if "--smoke-test" in sys.argv:
        smoke_test()
    else:
        main()
