"""Caméra 1 débranchée, absente au lancement ou dossier vidéo inaccessible : l'écran le dit,
la commande continue, le film reprend tout seul dans un nouveau fichier."""

from __future__ import annotations

import logging
import queue
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import core.recorder as recorder_module
import main
from core.recorder import Recorder, RecorderEvent, camera_count, reopen_camera
from tests.test_deux_cameras import _FakeCap

FAST = {720: 200, 1080: 200}


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(recorder_module, "RETRY_S", 0.05)
    monkeypatch.setattr(recorder_module, "READ_FAIL_S", 0.05)
    monkeypatch.setattr(recorder_module, "STALE_S", 1.0)
    monkeypatch.setattr(Recorder, "_beep", lambda self: None)


def _wait(condition, seconds: float = 5.0) -> None:
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, "condition jamais atteinte"
        time.sleep(0.005)


def _cameras(monkeypatch, by_index: dict[int, list]) -> None:
    """`by_index` : ce que donne chaque ouverture, dans l'ordre ; la dernière valeur se répète."""
    monkeypatch.setattr(
        recorder_module, "open_camera", lambda i: by_index[i].pop(0) if len(by_index[i]) > 1 else by_index[i][0]
    )


def _videos(folder: Path) -> dict[str, tuple[int, int, int]]:
    """Nom -> largeur, hauteur, nombre d'images : le fichier se relit, il n'est pas tronqué."""
    out = {}
    for path in sorted(folder.rglob("*.mp4")):
        cap = cv2.VideoCapture(str(path))
        out[path.name] = tuple(
            int(cap.get(p)) for p in (cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT, cv2.CAP_PROP_FRAME_COUNT)
        )
        cap.release()
    return out


def _events(rec: Recorder) -> list[str]:
    out = []
    while True:
        try:
            out.append(rec.events.get_nowait().type)
        except queue.Empty:
            return out


class TestCamera1Lost:
    def test_unplugged_while_recording_then_back(self, tmp_path, monkeypatch):
        lost = _FakeCap(refuses_1080=True, fps_by_height=FAST)
        plugged = [None]  # rebranchée quand le test le décide
        opened: list[int] = []

        def open_camera(index):
            opened.append(index)
            return lost if len(opened) == 1 else plugged[0]

        monkeypatch.setattr(recorder_module, "open_camera", open_camera)
        rec = Recorder(output_dir=tmp_path)
        rec.start()
        try:
            assert rec.film_problem == ""
            rec.start_recording("123456")
            _wait(lambda: rec._writer_queue is not None)
            time.sleep(0.1)
            lost.good = 0  # câble débranché
            _wait(lambda: rec.film_problem == "camera")
            assert lost.released and rec.is_recording and rec.recording_order_id == "123456"
            _wait(lambda: len(opened) >= 4)  # rouverte sans cesse, pas une seule fois

            # La douchette continue : commande suivante sans image, puis la caméra revient en 1080p.
            rec.stop_recording(reason="scan_serial")
            rec.start_recording("234567")
            assert rec.recording_order_id == "234567" and rec.film_problem == "camera"
            plugged[0] = _FakeCap(fps_by_height=FAST)
            _wait(lambda: rec.film_problem == "" and rec._writer_queue is not None)
            time.sleep(0.2)
        finally:
            rec.stop()
        videos = _videos(tmp_path)
        assert {n: v[:2] for n, v in videos.items()} == {"123456.mp4": (1280, 720), "234567.mp4": (1920, 1080)}
        assert all(v[2] > 0 for v in videos.values())
        assert _events(rec) == ["recording_started", "recording_stopped"] * 2  # aucune erreur masquante

    def test_same_order_goes_on_in_a_new_file(self, tmp_path, monkeypatch):
        first = _FakeCap(refuses_1080=True, fps_by_height=FAST)
        _cameras(monkeypatch, {0: [first, _FakeCap(fps_by_height=FAST)]})
        rec = Recorder(output_dir=tmp_path)
        rec.start()
        try:
            rec.start_recording("123456")
            _wait(lambda: rec._writer_queue is not None)
            time.sleep(0.1)
            first.good = 0
            _wait(lambda: rec.resolution == (1920, 1080) and rec._writer_queue is not None)
            time.sleep(0.1)
        finally:
            rec.stop()
        assert {n: v[:2] for n, v in _videos(tmp_path).items()} == {"123456.mp4": (1280, 720), "123456_1.mp4": (1920, 1080)}

    def test_one_missed_read_does_not_cut_the_recording(self, tmp_path, monkeypatch):
        cap = _FakeCap(fps_by_height=FAST)
        real_read, misses = cap.read, [False]
        cap.read = lambda: (False, None) if misses and misses.pop() else real_read()
        misses.clear()
        _cameras(monkeypatch, {0: [cap]})
        monkeypatch.setattr(recorder_module, "READ_FAIL_S", 1.0)
        rec = Recorder(output_dir=tmp_path)
        rec.start()
        try:
            rec.start_recording("123456")
            _wait(lambda: rec._writer_queue is not None)
            misses.append(True)
            _wait(lambda: not misses)
            time.sleep(0.3)
            assert not cap.released and rec.film_problem == ""
        finally:
            rec.stop()
        assert list(_videos(tmp_path)) == ["123456.mp4"]

    def test_missing_at_launch_then_plugged(self, tmp_path, monkeypatch):
        _cameras(monkeypatch, {0: [None, None, _FakeCap(fps_by_height=FAST)]})
        rec = Recorder(output_dir=tmp_path)
        rec.start()
        try:
            assert rec.film_problem == "camera"
            _wait(lambda: rec.film_problem == "")
        finally:
            rec.stop()

    def test_second_camera_films_alone_then_both_restart_together(self, tmp_path, monkeypatch):
        cam2 = _FakeCap(refuses_1080=True, fps_by_height=FAST)
        main_camera: list = [None]
        monkeypatch.setattr(recorder_module, "open_camera", lambda i: cam2 if i == 1 else main_camera[0])
        rec = Recorder(output_dir=tmp_path, camera2_index=1)
        rec.start()
        try:
            _wait(lambda: rec.camera2.ok)
            assert rec.film_problem == "camera2_only"
            rec.start_recording("123456")
            assert rec.film_problem == "camera2_only"
            time.sleep(0.2)
            assert list(_videos(tmp_path)) == ["123456.mp4"]  # sous le nom que le site demande
            main_camera[0] = _FakeCap(fps_by_height=FAST)
            _wait(lambda: rec.film_problem == "" and rec.camera2.is_recording and rec._writer_queue is not None)
            time.sleep(0.2)
        finally:
            rec.stop()
        assert {n: v[:2] for n, v in _videos(tmp_path).items()} == {
            "123456.mp4": (1280, 720),
            "123456_1.mp4": (1920, 1080),
            "123456_1-cam2.mp4": (1280, 720),
        }

    def test_rec_is_not_drawn_without_images(self, tmp_path):
        rec = Recorder(output_dir=tmp_path, scan_enabled=False)
        rec.start_recording("123456")
        black = np.zeros((540, 960, 3), dtype=np.uint8)
        assert rec.film_problem == "camera"  # aucune image, même si la lecture reste bloquée
        assert not rec.decorate_display_frame(black.copy()).any()
        rec._record_frame_time(time.time())
        assert rec.decorate_display_frame(black.copy()).any()
        rec.stop_recording(wait=True)

    def test_a_missing_camera_never_makes_us_open_the_other_one(self, monkeypatch):
        # Windows renumérote : la caméra 0 débranchée, « 0 » désigne celle qui filme encore.
        monkeypatch.setattr(recorder_module, "open_camera", lambda i: "ouverte")
        monkeypatch.setattr(recorder_module, "camera_count", lambda: 1)
        assert reopen_camera(0, seen=2) is None
        assert reopen_camera(0, seen=1) == "ouverte"  # toutes branchées : simple panne de lecture
        assert reopen_camera(0, seen=0) == "ouverte"  # première ouverture
        monkeypatch.setattr(recorder_module, "camera_count", lambda: 0)
        assert reopen_camera(0, seen=2) == "ouverte"  # inconnu : on essaie

    def test_camera_count_works_on_this_system(self, caplog):
        # Lancé aussi sous Windows par la CI : l'appel système y est réel.
        with caplog.at_level(logging.WARNING):
            assert camera_count() >= 0
        assert "camera_count_failed" not in caplog.text


class TestVideoFolder:
    def test_unreachable_folder_is_reported_and_retried(self, tmp_path):
        folder = tmp_path / "disque"
        folder.write_text("débranché")  # mkdir lève une OSError, comme un disque absent
        rec = Recorder(output_dir=folder)
        frame = np.zeros((48, 64, 3), dtype=np.uint8)

        def film() -> None:
            rec._record_frame_time(time.time())
            rec._enqueue_recording_frame(frame.copy())

        film()
        rec.start_recording("123456")
        film()
        assert rec.film_problem == "folder" and rec.is_recording
        folder.unlink()  # le disque revient
        time.sleep(0.06)
        for _ in range(5):
            film()
        assert rec.film_problem == ""
        rec.stop_recording(wait=True)
        assert list(_videos(folder)) == ["123456.mp4"]

    def test_tmo_starts_without_the_folder(self, tmp_path):
        folder = tmp_path / "disque"
        folder.write_text("débranché")
        main._prepare_output_dir(folder, 45)  # ne lève rien : la fenêtre s'ouvre

    def test_refused_file_leaves_nothing_behind(self, tmp_path, monkeypatch):
        class _Refused:
            def __init__(self, path, *_a) -> None:
                Path(path).touch()

            def isOpened(self) -> bool:  # noqa: N802
                return False

        monkeypatch.setattr(recorder_module.cv2, "VideoWriter", _Refused)
        monkeypatch.setattr(recorder_module.cv2, "VideoWriter_fourcc", lambda *_a: 0, raising=False)
        rec = Recorder(output_dir=tmp_path)
        rec._record_frame_time(time.time())
        rec.start_recording("123456")
        rec._enqueue_recording_frame(np.zeros((48, 64, 3), dtype=np.uint8))
        assert rec.film_problem == "folder"
        assert list(tmp_path.rglob("*.mp4")) == []


def _app(**kw) -> SimpleNamespace:
    """TmoApp sans écran : les vraies méthodes, un faux `after`."""
    app = SimpleNamespace(_closing=False, scheduled=[], **kw)
    app.after = lambda ms, fn: app.scheduled.append(fn)
    app._poll_events = app._poll_serial_scanner = "relance"
    return app


def _boom(*_a, **_k):
    raise RuntimeError("panne")


class TestLoopsKeepGoing:
    @pytest.mark.parametrize("closing", [False, True])
    def test_scanner_loop_survives_an_error(self, closing):
        lines: queue.Queue[str] = queue.Queue()
        lines.put("Tk-123456")
        app = _app(_serial_scanner=SimpleNamespace(lines=lines))

        def start(*_a, **_k):
            app._closing = closing
            _boom()

        app._start_from_raw = start
        main.TmoApp._poll_serial_scanner(app)
        assert app.scheduled == ([] if closing else ["relance"])

    def test_event_loop_survives_an_error(self):
        events: queue.Queue[RecorderEvent] = queue.Queue()
        events.put(RecorderEvent(type="error"))
        app = _app(recorder=SimpleNamespace(events=events), _handle_event=_boom)
        main.TmoApp._poll_events(app)
        assert app.scheduled == ["relance"]


class TestScreen:
    def test_status_never_claims_a_recording_without_images(self):
        said: list[str] = []
        app = SimpleNamespace(recorder=SimpleNamespace(recording_order_id="123456"), _set_status=said.append)
        for app._film_problem in ("", "camera"):
            main.TmoApp._restore_recording_status(app)
        assert said == ["Enregistrement en cours : 123456", "Préparation en cours : 123456"]

    def test_overlay_says_rec_only_when_filming(self):
        shown: dict[str, dict] = {"dot": {}, "status": {}, "order": {}}
        label = lambda name: SimpleNamespace(configure=lambda **kw: shown[name].update(kw))  # noqa: E731
        overlay = SimpleNamespace(_dot=label("dot"), status_label=label("status"), order_id_label=label("order"))
        show = main.OverlayWindow.set_status

        show(overlay, "Enregistrement en cours : 123456")
        assert shown["status"]["text"] == "REC"
        show(overlay, "Préparation en cours : 123456", main.FILM_PROBLEMS["camera"][1])
        assert shown["status"]["text"] == "Rien n'est filmé" and shown["status"]["text_color"] == "#ef4444"
        assert "123456" in shown["order"]["text"]
        show(overlay, "Prêt", main.FILM_PROBLEMS["camera"][1])
        assert shown["status"]["text"] == "Rien n'est filmé" and shown["order"]["text"] == ""
        show(overlay, "Prêt")
        assert shown["status"]["text"] == "PRÊT"
