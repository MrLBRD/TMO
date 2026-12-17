"""Tests for core/video_jobs.py — recherche des fichiers, réencodage, envoi par morceaux, reprise,
recul après échecs, pause pendant un enregistrement, journaux expurgés."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import cv2
import numpy as np
import pytest
import requests

from core import video_jobs
from core.recorder import Recorder
from core.video_jobs import Interrupted, VideoJobs, build_logs_payload, find_order_videos, prepare_video
from tests.prep_video_fakes import REQUEST_ID, VIDEO_ID, FakeSite, make_link


def _video(out: Path, day: str, name: str, content: bytes = b"0123456789") -> Path:
    path = out.joinpath(*day.split("/"), name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ---------------------------------------------------------------------------
# find_order_videos
# ---------------------------------------------------------------------------

class TestFindOrderVideos:
    def test_all_days_and_refilms_oldest_first(self, tmp_path):
        b = _video(tmp_path, "2026/12/12", "123456_1.mp4")
        a = _video(tmp_path, "2026/12/12", "123456.mp4")
        c = _video(tmp_path, "2026/12/13", "123456.mp4")
        old = _video(tmp_path, "2026/11/30", "123456_2.mp4")
        _video(tmp_path, "2026/12/12", "1234567.mp4")
        _video(tmp_path, "2026/12/12", "123456_x.mp4")
        _video(tmp_path, "2026/12/12", "123456.mp4.part")
        assert find_order_videos(tmp_path, "123456") == [old, a, b, c]

    @pytest.mark.parametrize("bad", ["../123456", "12345678901", "1234", "12345/..", "١٢٣٤٥٦", "123456\n", "", ".*", "[0-9]{6}"])
    def test_trapped_order_id_reads_nothing(self, tmp_path, bad):
        _video(tmp_path, "2026/12/12", "123456.mp4")
        assert find_order_videos(tmp_path, bad) == []

    @pytest.mark.skipif(os.name == "nt", reason="symlink fichier : droits admin sous Windows")
    def test_symlinked_file_not_followed(self, tmp_path):
        outside = tmp_path / "secret.mp4"
        outside.write_bytes(b"x")
        out = tmp_path / "out"
        day = out / "2026" / "12" / "12"
        day.mkdir(parents=True)
        (day / "123456.mp4").symlink_to(outside)
        assert find_order_videos(out, "123456") == []

    @pytest.mark.skipif(os.name == "nt", reason="symlink fichier : droits admin sous Windows")
    def test_symlink_to_another_order_inside_output_not_followed(self, tmp_path):
        other = _video(tmp_path, "2026/12/11", "999999.mp4")
        link = tmp_path / "2026" / "12" / "12" / "123456.mp4"
        link.parent.mkdir(parents=True)
        link.symlink_to(other)
        assert find_order_videos(tmp_path, "123456") == []

    @pytest.mark.skipif(os.name == "nt", reason="symlink fichier : droits admin sous Windows")
    def test_resolved_path_must_stay_under_output(self, tmp_path, monkeypatch):
        monkeypatch.setattr(video_jobs, "_is_link", lambda p: False)  # seconde barrière seule
        outside = tmp_path / "secret.mp4"
        outside.write_bytes(b"x")
        day = tmp_path / "out" / "2026" / "12" / "12"
        day.mkdir(parents=True)
        (day / "123456.mp4").symlink_to(outside)
        assert find_order_videos(tmp_path / "out", "123456") == []

    @pytest.mark.skipif(os.name == "nt", reason="symlink dossier : droits admin sous Windows")
    def test_symlinked_day_not_followed(self, tmp_path):
        target = tmp_path / "elsewhere"
        _video(target, "x", "123456.mp4")
        out = tmp_path / "out"
        (out / "2026" / "12").mkdir(parents=True)
        (out / "2026" / "12" / "12").symlink_to(target / "x")
        assert find_order_videos(out, "123456") == []


# ---------------------------------------------------------------------------
# Réencodage
# ---------------------------------------------------------------------------

def _real_mp4v(path: Path, size=(64, 48), frames=30, fps=30.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    for i in range(frames):
        w.write(np.full((size[1], size[0], 3), i * 8 % 255, dtype=np.uint8))
    w.release()
    return path


class TestPrepareVideo:
    def test_opencv_halves_frame_rate(self, tmp_path):
        src = _real_mp4v(tmp_path / "123456.mp4")
        dst = tmp_path / "out.mp4"
        assert video_jobs.encode_opencv(src, dst, lambda: False, api=cv2.CAP_ANY, fourcc="mp4v")
        cap = cv2.VideoCapture(str(dst))
        assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == 15
        cap.release()

    def test_out_size_keeps_1080p_and_caps_above(self):
        assert video_jobs._out_size(2560, 1440) == (1920, 1080)
        assert video_jobs._out_size(1920, 1080) == (1920, 1080)
        assert video_jobs._out_size(1280, 720) == (1280, 720)

    def test_encoding_stops_when_recording_starts(self, tmp_path):
        src = _real_mp4v(tmp_path / "123456.mp4")
        with pytest.raises(Interrupted):
            video_jobs.encode_opencv(src, tmp_path / "out.mp4", lambda: True, api=cv2.CAP_ANY, fourcc="mp4v")

    def test_falls_back_to_mp4v_untouched(self, tmp_path):
        src = _real_mp4v(tmp_path / "123456.mp4")
        before = src.read_bytes()
        failing = [lambda s, d, stop: False, lambda s, d, stop: (_ for _ in ()).throw(RuntimeError("x"))]
        prepared = prepare_video(src, tmp_path / "work", lambda: False, failing)
        assert (prepared.codec, prepared.path, prepared.temporary) == ("mp4v", src, False)
        assert prepared.duration_s == 1
        assert src.read_bytes() == before
        assert list((tmp_path / "work").iterdir()) == []

    def test_interrupted_encoder_leaves_no_temp(self, tmp_path):
        src = _real_mp4v(tmp_path / "123456.mp4")

        def enc(s, d, stop):
            d.write_bytes(b"partial")
            raise Interrupted()

        with pytest.raises(Interrupted):
            prepare_video(src, tmp_path / "work", lambda: False, [enc])
        assert list((tmp_path / "work").iterdir()) == []


# ---------------------------------------------------------------------------
# Relève et envoi
# ---------------------------------------------------------------------------

def _copy_encoder(s: Path, d: Path, stop) -> bool:
    d.write_bytes(b"H264" + s.read_bytes())
    return True


@pytest.fixture
def env(tmp_path, monkeypatch):
    out = tmp_path / "output"
    src = _video(out, "2026/12/12", "271834.mp4", b"A" * 10)
    site = FakeSite()
    site.requests = [{"request_id": REQUEST_ID, "order_id": 271834, "resume": []}]
    notes: list[tuple[str, str]] = []
    jobs = VideoJobs(
        link_factory=lambda: make_link(site),
        output_dir=lambda: out,
        app_version="9.9.9",
        state_path=tmp_path / "state.json",
        work_dir=tmp_path / "work",
        notify=lambda level, text: notes.append((level, text)),
        encoders=[_copy_encoder],
    )
    monkeypatch.setattr(video_jobs, "probe_video", lambda p: (1280, 720, 30.0, 300))
    return jobs, site, src, notes, tmp_path


def test_full_cycle_sends_in_chunks_and_cleans_up(env, caplog):
    jobs, site, src, notes, tmp = env
    caplog.set_level(logging.INFO, logger="core.video_jobs")
    jobs.run_once()
    assert site.assembled() == b"H264" + b"A" * 10
    assert len(site.chunks) == 4  # 14 octets / 4
    init = site.inits[0]
    assert (init["source_name"], init["codec"], init["bytes"], init["duration_s"]) == ("271834.mp4", "h264", 14, 10)
    assert len(init["recorded_at"]) == 19 and init["recorded_at"][10] == " "
    assert site.completed == 1 and site.results == [{"found": 1}]
    assert src.read_bytes() == b"A" * 10
    assert list((tmp / "work").iterdir()) == []
    assert ("ok", "Vidéo envoyée : commande 271834") in notes
    assert "raw_bytes=10 sent_bytes=14 duration_s=10" in caplog.text
    assert site.routes()[0].endswith("/poll")


def test_no_video_answers_found_zero(env):
    jobs, site, src, _, _ = env
    src.unlink()
    jobs.run_once()
    assert site.results == [{"found": 0}] and site.inits == []


def test_mp4v_sent_as_is_when_no_encoder(env):
    jobs, site, src, _, _ = env
    jobs._encoders = []
    jobs.run_once()
    assert site.inits[0]["codec"] == "mp4v"
    assert site.assembled() == b"A" * 10
    assert src.exists()


def test_resume_after_network_cut(env):
    jobs, site, src, _, tmp = env
    site.fail["/chunks/2"] = requests.ConnectionError("coupure")
    jobs.run_once()
    assert jobs.failures == 1 and site.completed == 0 and site.results == []
    sent_before = len([r for r in site.routes() if "/chunks/" in r])
    # Le site renvoie la demande avec les morceaux déjà reçus.
    site.requests[0]["resume"] = [{"video_id": VIDEO_ID, "chunk_bytes": 4, "received_chunks": [0, 1]}]
    jobs.run_once()
    chunk_routes = [r for r in site.routes() if "/chunks/" in r][sent_before:]
    assert chunk_routes == [f"/wcbm-tmo/v1/videos/{VIDEO_ID}/chunks/2", f"/wcbm-tmo/v1/videos/{VIDEO_ID}/chunks/3"]
    assert len(site.inits) == 1  # pas de nouvel init : reprise de la même vidéo
    assert site.assembled() == b"H264" + b"A" * 10
    assert site.results == [{"found": 1}] and jobs.failures == 0
    assert list((tmp / "work").iterdir()) == []


def test_stops_at_first_error_and_backs_off_after_three(env):
    jobs, site, _, notes, _ = env
    for i in range(3):
        site.fail["/poll"] = (503, {"code": "unavailable"})
        jobs.run_once()
        assert site.routes()[-1].endswith("/poll")  # rien d'autre après l'échec
    assert jobs.failures == 3 and jobs.next_delay() == video_jobs.BACKOFF_S
    assert notes[-1] == ("error", "Vidéo : site injoignable")
    jobs.run_once()
    assert jobs.failures == 0 and jobs.next_delay() == 120


def test_revoked_key_stops_polling(env):
    jobs, site, _, notes, _ = env
    site.sign = False
    site.fail["/poll"] = (403, {"code": "revoked"})
    jobs.run_once()
    n = len(site.calls)
    jobs.run_once()
    assert len(site.calls) == n and jobs.revoked
    assert notes[-1] == ("error", "Vidéo : poste dissocié du site")


def test_clock_skew_shown(env):
    jobs, site, _, notes, _ = env
    site.sign = False
    site.fail["/poll"] = (401, {"code": "clock_skew", "server_time": 1_000_000_000_000})
    jobs.run_once()
    assert notes[-1] == ("warn", "Vidéo : horloge du PC décalée")


def test_unsigned_poll_triggers_nothing(env):
    jobs, site, _, _, _ = env
    site.sign = False
    jobs.run_once()
    assert site.routes() == ["/wcbm-tmo/v1/poll"] and jobs.failures == 1


def test_bad_request_from_site_ignored(env):
    jobs, site, _, _, _ = env
    site.requests = [{"request_id": "../../x", "order_id": "271834"}, {"request_id": REQUEST_ID, "order_id": "1/2"}]
    jobs.run_once()
    assert site.routes() == ["/wcbm-tmo/v1/poll"]


class TestPauseDuringRecording:
    def test_nothing_sent_while_recording_then_resumes_after_60s(self, env):
        jobs, site, _, notes, _ = env
        now = [1000.0]
        jobs.clock = lambda: now[0]
        jobs.notify_recording(True)
        jobs.run_once()
        assert site.routes() == ["/wcbm-tmo/v1/poll"] and site.inits == []
        assert json.loads(site.calls[0][1])["recording"] is True
        assert notes[-1][0] == "info" and jobs.next_delay() == 61
        jobs.notify_recording(False)
        now[0] += 30
        jobs.run_once()
        assert site.inits == []
        now[0] += 31
        jobs.run_once()
        assert site.results == [{"found": 1}]

    def test_upload_stops_when_recording_starts_mid_way(self, env):
        jobs, site, _, _, _ = env
        site.on_chunk = lambda n: n == 0 and jobs.notify_recording(True)
        jobs.run_once()
        assert sorted(site.chunks) == [0] and site.completed == 0 and site.results == []
        assert jobs.failures == 0 and jobs.paused


# ---------------------------------------------------------------------------
# Journaux du poste
# ---------------------------------------------------------------------------

def _write_logs(tmp: Path) -> tuple[Path, Path]:
    log_file = tmp / "tmo.log"
    log_file.write_text("ligne 1\nrecording_stopped order_id=1 reason=dms\nsecret=abcd1234 X-TMO-Signature: ffee\n")
    (tmp / "tmo.log.1").write_text("ancienne\x00ligne\n")
    config_file = tmp / "config.json"
    config_file.write_text(json.dumps({
        "site_url": "https://shop.example", "video_key_id": "k3y1d0x9",
        "video_key_protected": "dpapi:SECRETVALUE", "nested": {"api_key": "K"}, "camera_index": 0,
    }))
    return log_file, config_file


def test_logs_payload_redacted(tmp_path):
    payload = build_logs_payload(*_write_logs(tmp_path))
    dumped = json.dumps(payload)
    for leaked in ("SECRETVALUE", "video_key_protected", "k3y1d0x9", "api_key", "abcd1234", "ffee"):
        assert leaked not in dumped
    assert payload["config"]["site_url"] == "https://shop.example"
    assert [f["name"] for f in payload["files"]] == ["tmo.log", "tmo.log.1"]
    assert "\x00" not in payload["files"][1]["content"]
    assert "reason=dms" in payload["files"][0]["content"]


def test_logs_payload_capped_keeps_newest_tail(tmp_path):
    log_file, config_file = _write_logs(tmp_path)
    log_file.write_text("A" * 5000 + "FIN")
    payload = build_logs_payload(log_file, config_file, limit=1000)
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 1000
    assert [f["name"] for f in payload["files"]] == ["tmo.log"]
    assert payload["files"][0]["content"].endswith("FIN")


def test_logs_sent_when_requested_never_while_recording(env, monkeypatch):
    jobs, site, src, _, tmp = env
    log_file, config_file = _write_logs(tmp)
    monkeypatch.setattr(video_jobs.app_config, "log_path", lambda: log_file)
    monkeypatch.setattr(video_jobs.app_config, "config_path", lambda: config_file)
    site.requests = []
    site.logs_requested = True
    jobs.notify_recording(True)
    jobs.run_once()
    assert site.logs is None
    jobs.notify_recording(False)
    jobs.clock = lambda: 10**9
    jobs.run_once()
    assert site.calls[-1][2]["Content-Type"] == "application/gzip"
    assert "SECRETVALUE" not in json.dumps(site.logs)
    assert site.logs["files"][0]["name"] == "tmo.log"


# ---------------------------------------------------------------------------
# Raison d'arrêt dans tmo.log (enquête vidéo coupée)
# ---------------------------------------------------------------------------

def test_recording_logs_source_and_stop_reason(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="core.recorder")
    rec = Recorder(output_dir=tmp_path)
    rec._frame_size = (64, 48)
    rec.start_recording("12345", source="scan_serial")
    rec._handle_order_id("67890")
    rec.stop_recording(wait=True, reason="stop_button")
    rec.start_recording("11111", source="overlay")
    rec.stop(reason="close")
    lines = [r.getMessage() for r in caplog.records]
    assert any("recording_started order_id=12345" in m and m.endswith("source=scan_serial") for m in lines)
    assert any("recording_stopped order_id=12345" in m and m.endswith("reason=scan_camera") for m in lines)
    assert any("recording_started order_id=67890" in m and m.endswith("source=scan_camera") for m in lines)
    assert any("recording_stopped order_id=67890" in m and m.endswith("reason=stop_button") for m in lines)
    assert any("recording_stopped order_id=11111" in m and m.endswith("reason=close") for m in lines)


# ---------------------------------------------------------------------------
# Contrat figé §11 (codes d'erreur)
# ---------------------------------------------------------------------------

def test_result_request_closed_is_not_a_failure(env):
    jobs, site, _, _, tmp = env
    site.fail["/result"] = (409, {"code": "request_closed"})
    jobs.run_once()
    assert jobs.failures == 0
    assert json.loads((tmp / "state.json").read_text())["done"] == {}


def test_signed_request_error_reported_once(env):
    jobs, site, _, _, _ = env
    site.fail["/videos"] = (507, {"code": "quota_full"})
    jobs.run_once()
    assert site.results == [{"found": 0, "error": "quota_full (HTTP 507)"}] and jobs.failures == 1


def test_unsigned_error_triggers_nothing(env):
    jobs, site, _, _, _ = env
    original = site._reply

    def unsigned_on_init(ts, status, body, headers=None):
        resp = original(ts, status, body, headers)
        if status == 507:
            resp.headers.pop("X-WCBM-Signature")
        return resp

    site._reply = unsigned_on_init
    site.fail["/videos"] = (507, {"code": "quota_full"})
    jobs.run_once()
    assert site.results == [] and site.routes()[-1].endswith("/videos")


def test_rejected_file_reinitialised_next_cycle(env):
    jobs, site, _, _, tmp = env
    site.fail["/complete"] = (422, {"code": "file_hash_mismatch"})
    jobs.run_once()
    assert json.loads((tmp / "state.json").read_text())["videos"] == {}
    assert list((tmp / "work").iterdir()) == []
    jobs.run_once()
    assert len(site.inits) == 2 and site.results[-1] == {"found": 1}


def test_log_lines_redacted_to_end_of_line(tmp_path):
    log_file, config_file = _write_logs(tmp_path)
    log_file.write_text("a video_key_protected: dpapi:XYZ fin\nb token=ABC DEF\nprep_video_error kind=signature status=401\n")
    content = build_logs_payload(log_file, config_file)["files"][0]["content"]
    assert "XYZ" not in content and "fin" not in content and "DEF" not in content
    assert "kind=signature status=401" in content
