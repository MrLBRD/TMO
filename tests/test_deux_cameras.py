"""Deux caméras : fichiers synchronisés, incrustation à la demande, 2e caméra débranchée,
résolution réglable par caméra, vue demandée par le site."""

from __future__ import annotations

import json
import queue
import time
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest

import core.recorder as recorder_module
from core import video_jobs
from core.config import AppConfig, load_config, save_config
from core.recorder import Recorder, RecorderEvent, SecondCamera, camera2_path, choose_resolution
from core.video_jobs import VideoJobs, compose_pip, find_twin, parse_poll
from tests.prep_video_fakes import REQUEST_ID, FakeSite, make_link


class _Writer:
    def __init__(self) -> None:
        self.count = 0

    def write(self, frame) -> None:
        self.count += 1

    def release(self) -> None:
        pass


def _run_writer(fps: float, t0: float, first: float, last: float, end_ts: float, drop_tail: bool = False) -> float:
    """Images de `first` à `last` (secondes après t0) à `fps` ; renvoie la durée du fichier."""
    w = _Writer()
    q: queue.Queue = queue.Queue()
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    t = first
    while t <= last:
        q.put((frame.copy(), t0 + t))
        t += 1 / fps
    q.put(None)
    control = {"t0": t0, "drop_tail": drop_tail, "tail_buffer_frames": int(fps), "target_fps": fps, "end_ts": t0 + end_ts}
    Recorder._writer_loop(w, q, control)
    return w.count / fps


class TestSync:
    def test_two_cameras_same_start_and_end(self):
        # Caméra 1 à 30 i/s, première image 40 ms après le départ ; caméra 2 à 12 i/s, 150 ms après.
        t0 = 1_000_000.0
        d1 = _run_writer(30.0, t0, 0.04, 20.0, 20.0)
        d2 = _run_writer(12.0, t0, 0.15, 20.0, 20.0)
        assert d1 == pytest.approx(20.0, abs=1 / 12)
        assert d2 == pytest.approx(20.0, abs=1 / 12)

    def test_scan_of_next_ticket_cuts_the_same_second_on_both(self):
        t0 = 1_000_000.0
        assert _run_writer(30.0, t0, 0.0, 20.0, 19.0, drop_tail=True) == pytest.approx(19.0, abs=0.1)
        assert _run_writer(12.0, t0, 0.0, 20.0, 19.0, drop_tail=True) == pytest.approx(19.0, abs=0.1)

    def test_a_camera_lost_midway_is_not_stretched_to_the_end(self):
        # Débranchée à 5 s : le fichier s'arrête là (3 s de dernière image au plus), pas à 20 s.
        assert _run_writer(30.0, 1_000_000.0, 0.0, 5.0, 20.0) == pytest.approx(8.0, abs=0.1)

    def test_camera2_file_sits_next_to_the_main_one(self):
        assert camera2_path(Path("out/2026/12/17/123456_1.mp4")) == Path("out/2026/12/17/123456_1-cam2.mp4")


class _FakeCap:
    """Caméra factice : `good` images puis débranchée."""

    def __init__(self, good: int = 10**9, size=(1280, 720), refuses_1080: bool = False, fps_by_height=None) -> None:
        self.good = good
        self.size = size
        self.refuses_1080 = refuses_1080
        self.fps_by_height = fps_by_height or {}
        self.released = False

    def isOpened(self) -> bool:  # noqa: N802
        return True

    def set(self, prop, value) -> bool:
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            h = 720 if (self.refuses_1080 and value >= 1080) else int(value)
            self.size = ({720: 1280, 1080: 1920}[h], h)
        return True

    def get(self, prop) -> float:
        return 30.0

    def read(self):
        fps = self.fps_by_height.get(self.size[1])
        if fps:
            time.sleep(1 / fps)
        if self.good <= 0:
            return False, None
        self.good -= 1
        return True, np.zeros((self.size[1], self.size[0], 3), dtype=np.uint8)

    def release(self) -> None:
        self.released = True


class TestResolution:
    def test_auto_keeps_1080p_when_the_camera_holds_it(self):
        size, holds = choose_resolution(_FakeCap(fps_by_height={1080: 200, 720: 200}), 0)
        assert size == (1920, 1080) and holds is True

    def test_auto_falls_back_to_720p_when_1080p_is_refused(self):
        size, holds = choose_resolution(_FakeCap(refuses_1080=True), 0)
        assert size == (1280, 720) and holds is False

    def test_auto_takes_720p_when_1080p_is_too_slow(self):
        size, holds = choose_resolution(_FakeCap(fps_by_height={1080: 15, 720: 30}), 0)
        assert size == (1280, 720) and holds is False

    def test_auto_keeps_1080p_when_light_is_the_limit(self):
        # Lumière faible : 15 i/s dans les deux tailles, le 720p n'apporte rien.
        size, _ = choose_resolution(_FakeCap(fps_by_height={1080: 15, 720: 15}), 0)
        assert size == (1920, 1080)

    def test_forced_720p(self):
        assert choose_resolution(_FakeCap(), 720)[0] == (1280, 720)

    def test_config_heights_and_camera2_roundtrip(self, tmp_path):
        path = tmp_path / "config.json"
        with patch("core.config.config_path", return_value=path):
            save_config(AppConfig(camera_height=1080, camera2_index=1, camera2_height=720))
            loaded, _ = load_config()
            assert (loaded.camera_height, loaded.camera2_index, loaded.camera2_height) == (1080, 1, 720)
            path.write_text(json.dumps({"camera_height": 2160, "camera2_index": -7}), encoding="utf-8")
            loaded, _ = load_config()
            assert (loaded.camera_height, loaded.camera2_index) == (0, -1)  # pas de 4K ; -1 = aucune

    def test_no_second_camera_by_default(self, tmp_path):
        assert AppConfig().camera2_index == -1
        assert Recorder(output_dir=tmp_path).camera2 is None
        assert Recorder(output_dir=tmp_path, camera_index=1, camera2_index=1).camera2 is None  # même caméra


class TestCameraUnplugged:
    def test_unplugged_second_camera_warns_and_closes_its_file_only(self, tmp_path, monkeypatch):
        caps = [_FakeCap(good=40, fps_by_height={720: 200}), _FakeCap(fps_by_height={720: 200})]
        monkeypatch.setattr(recorder_module, "open_camera", lambda i: caps.pop(0) if caps else None)
        monkeypatch.setattr(SecondCamera, "RETRY_S", 0.05)
        events: queue.Queue[RecorderEvent] = queue.Queue()
        cam = SecondCamera(1, events, height_pref=720)
        cam.start()
        try:
            deadline = time.time() + 3
            while not cam.ok and time.time() < deadline:
                time.sleep(0.01)
            cam.start_recording(tmp_path / "123456-cam2.mp4", time.time())
            assert cam._queue is not None
            seen: list[str] = []
            while "back" not in seen[1:] and time.time() < deadline:
                try:
                    seen.append(events.get(timeout=0.1).message or "")
                except queue.Empty:
                    pass
            assert seen[:3] == ["back", "lost", "back"]  # débranchée puis rebranchée toute seule
            assert cam._queue is None  # son fichier s'est arrêté au débranchement
        finally:
            cam.stop()
        assert (tmp_path / "123456-cam2.mp4").exists()

    def test_main_recording_survives_a_missing_second_camera(self, tmp_path, monkeypatch):
        monkeypatch.setattr(recorder_module, "open_camera", lambda i: None)
        rec = Recorder(output_dir=tmp_path, camera2_index=1)
        rec.camera2.start()
        try:
            msg = rec.events.get(timeout=2)
            assert (msg.type, msg.message) == ("camera2", "lost")
            rec._frame_size = (64, 48)
            rec.start_recording("123456")
            for _ in range(10):
                rec._enqueue_recording_frame(np.zeros((48, 64, 3), dtype=np.uint8))
            rec.stop_recording(wait=True)
        finally:
            rec.camera2.stop()
        files = sorted(p.name for p in tmp_path.rglob("*.mp4"))
        assert files == ["123456.mp4"]


def _mp4(path: Path, color: tuple[int, int, int], seconds: float, fps: float, size=(320, 180)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    for _ in range(int(seconds * fps)):
        w.write(np.full((size[1], size[0], 3), color, dtype=np.uint8))
    w.release()
    return path


def _frames(path: Path) -> list[np.ndarray]:
    cap = cv2.VideoCapture(str(path))
    out = []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        out.append(f)
    cap.release()
    return out


RED, BLUE = (0, 0, 255), (255, 0, 0)


def _is(pixel: np.ndarray, color: tuple[int, int, int]) -> bool:
    return bool(np.all(np.abs(pixel.astype(int) - np.array(color)) < 40))


class TestComposePip:
    def test_big_fills_the_frame_and_small_is_inset_top_right(self, tmp_path):
        big = _mp4(tmp_path / "1.mp4", RED, 2.0, 30.0)
        small = _mp4(tmp_path / "2.mp4", BLUE, 2.0, 12.0)
        assert compose_pip(big, small, tmp_path / "out.mp4", lambda: False)
        frames = _frames(tmp_path / "out.mp4")
        assert len(frames) == pytest.approx(30, abs=1)  # 2 s à 15 i/s
        f = frames[10]
        assert f.shape[:2] == (180, 320)
        assert _is(f[150, 20], RED) and _is(f[30, 290], BLUE)

    def test_inset_disappears_when_the_small_camera_stopped_early(self, tmp_path):
        big = _mp4(tmp_path / "1.mp4", RED, 2.0, 30.0)
        small = _mp4(tmp_path / "2.mp4", BLUE, 0.5, 30.0)
        assert compose_pip(big, small, tmp_path / "out.mp4", lambda: False)
        frames = _frames(tmp_path / "out.mp4")
        assert len(frames) == pytest.approx(30, abs=1)
        assert _is(frames[2][30, 290], BLUE) and _is(frames[-1][30, 290], RED)

    def test_small_takes_the_full_frame_when_the_big_one_stopped_early(self, tmp_path):
        big = _mp4(tmp_path / "2.mp4", BLUE, 0.5, 30.0)
        small = _mp4(tmp_path / "1.mp4", RED, 2.0, 30.0)
        assert compose_pip(big, small, tmp_path / "out.mp4", lambda: False)
        frames = _frames(tmp_path / "out.mp4")
        assert len(frames) == pytest.approx(30, abs=1)  # la preuve (caméra 1) va jusqu'au bout
        assert _is(frames[-1][150, 20], RED)

    def test_stops_when_a_recording_starts(self, tmp_path):
        big = _mp4(tmp_path / "1.mp4", RED, 2.0, 30.0)
        small = _mp4(tmp_path / "2.mp4", BLUE, 2.0, 30.0)
        with pytest.raises(video_jobs.Interrupted):
            compose_pip(big, small, tmp_path / "out.mp4", lambda: True)


def _copy_encoder(s: Path, d: Path, stop) -> bool:
    d.write_bytes(b"H264" + s.read_bytes())
    return True


@pytest.fixture
def two(tmp_path, monkeypatch):
    out = tmp_path / "output"
    main = _mp4(out / "2026" / "12" / "17" / "271834.mp4", RED, 1.0, 30.0)
    twin = _mp4(out / "2026" / "12" / "17" / "271834-cam2.mp4", BLUE, 1.0, 30.0)
    site = FakeSite()
    site.chunk_bytes = 1 << 20
    jobs = VideoJobs(
        link_factory=lambda: make_link(site),
        output_dir=lambda: out,
        app_version="9.9.9",
        state_path=tmp_path / "state.json",
        work_dir=tmp_path / "work",
        notify=lambda level, text: None,
        encoders=[_copy_encoder],
        cameras=lambda: 2,
    )
    return jobs, site, out, main, twin, tmp_path


def _ask(site: FakeSite, view: str | None) -> None:
    item = {"request_id": REQUEST_ID, "order_id": 271834, "resume": []}
    if view is not None:
        item["view"] = view
    site.requests = [item]


class TestViews:
    def test_old_site_without_view_gets_camera_1_only(self, two):
        jobs, site, *_ = two
        _ask(site, None)
        jobs.run_once()
        assert [i["source_name"] for i in site.inits] == ["271834.mp4"]
        assert site.results == [{"found": 1}]

    def test_both_files(self, two):
        jobs, site, *_ = two
        _ask(site, "both")
        jobs.run_once()
        assert [i["source_name"] for i in site.inits] == ["271834.mp4", "271834-cam2.mp4"]
        assert site.completed == 2 and site.results == [{"found": 2}]

    @pytest.mark.parametrize("view", ["pip1", "pip2"])
    def test_one_video_with_inset(self, two, view):
        jobs, site, _, main, twin, tmp = two
        _ask(site, view)
        jobs.run_once()
        assert [i["source_name"] for i in site.inits] == [f"271834-{view}.mp4"]
        sent = tmp / "sent.mp4"
        sent.write_bytes(site.assembled()[4:])  # sans l'en-tête du faux encodeur
        f = _frames(sent)[5]
        big, small = (RED, BLUE) if view == "pip1" else (BLUE, RED)
        assert _is(f[150, 20], big) and _is(f[30, 290], small)
        assert list((tmp / "work").iterdir()) == []  # composition et réencodage effacés
        assert main.exists() and twin.exists()

    def test_single_camera_station_sends_camera_1_whatever_the_view(self, two):
        jobs, site, _, _, twin, _ = two
        twin.unlink()
        _ask(site, "pip2")
        jobs.run_once()
        assert [i["source_name"] for i in site.inits] == ["271834.mp4"]

    def test_poll_tells_the_site_how_many_cameras(self, two):
        jobs, site, *_ = two
        jobs.run_once()
        assert json.loads(site.calls[0][1])["cameras"] == 2

    def test_unknown_view_is_ignored(self):
        data = {"requests": [{"request_id": REQUEST_ID, "order_id": 271834, "view": "../x"}]}
        assert parse_poll(data)[0] == [(REQUEST_ID, "271834", "")]

    def test_twin_link_is_not_followed(self, two):
        _, _, out, main, twin, tmp = two
        twin.unlink()
        other = _mp4(tmp / "ailleurs.mp4", BLUE, 0.2, 30.0)
        twin.symlink_to(other)
        assert find_twin(out, main) is None
