from __future__ import annotations

import base64
import hashlib
import json
import secrets
import subprocess
import time
import urllib.request
from pathlib import Path

from . import paths, resources, telemetry
from .paths import LOCAL_KEY_PATH, ensure_private_dir, now_iso, write_json_private

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
BIFROST_URL = "http://127.0.0.1:18078/v1/chat/completions"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _visual_role() -> dict:
    roles = resources.load_roles().get("local") or {}
    cfg = roles.get("visual-reviewer")
    return cfg if isinstance(cfg, dict) else {}


def _vision_chat(run_dir: Path, run_id: str, image: Path, prompt: str, max_tokens: int = 700) -> dict:
    role_cfg = _visual_role()
    registry_id = str(role_cfg.get("registry_id") or "")
    model_alias = str(role_cfg.get("model") or "")
    if not registry_id or not model_alias:
        return {"ok": False, "error": "visual_role_unconfigured"}
    data = image.read_bytes()
    b64 = base64.b64encode(data).decode("ascii")
    key = LOCAL_KEY_PATH.read_text(encoding="utf-8").strip()
    request_id = "vision-" + secrets.token_hex(6)
    lease = resources.acquire_lease(f"{run_id}-{request_id}", registry_id, deadline_s=180)
    decision = lease.get("decision") if isinstance(lease, dict) else None
    admitted = decision == "admitted" or (isinstance(lease, dict) and bool(lease.get("admitted"))) or (
        isinstance(lease, dict) and decision is None and resources.lease_id_from(lease) is not None
    )
    if not admitted:
        return {"ok": False, "error": "admission_not_admitted", "decision": decision, "lease": lease}
    lease_id = resources.lease_id_from(lease)
    started = time.monotonic()
    outcome = "failed"
    try:
        body = json.dumps(
            {
                "model": model_alias,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                        ],
                    }
                ],
                "max_tokens": max_tokens,
                "stream": False,
            }
        ).encode()
        req = urllib.request.Request(
            BIFROST_URL,
            data=body,
            headers={"Content-Type": "application/json", "x-bf-vk": key},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            resp_obj = json.loads(resp.read().decode("utf-8"))
        msg = ((resp_obj.get("choices") or [{}])[0].get("message") or {})
        text = (msg.get("content") or "").strip()
        if not text:
            return {"ok": False, "error": "empty_vision_response"}
        outcome = "completed"
        return {
            "ok": True,
            "request_id": request_id,
            "text": text,
            "usage": resp_obj.get("usage"),
            "elapsed_s": round(time.monotonic() - started, 2),
            "image_sha256": _sha256_file(image),
        }
    except Exception as exc:
        return {"ok": False, "error": "vision_request_failed", "detail": type(exc).__name__}
    finally:
        resources.release_lease(lease_id, f"{run_id}-{request_id}", outcome)
        telemetry.append_metric(
            run_dir,
            {
                "event": "visual_vision_call",
                "request_id": request_id,
                "outcome": outcome,
                "duration_s": round(time.monotonic() - started, 2),
            },
        )


def _make_image(path: Path, draw: str) -> None:
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=512x512:d=1",
            "-vf",
            draw,
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
        timeout=60,
    )


def ffprobe_checks(video: Path, sample_dir: Path) -> dict:
    cp = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "-count_frames", str(video)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if cp.returncode != 0:
        return {"ok": False, "error": "ffprobe_failed", "decoded": False}
    info = json.loads(cp.stdout or "{}")
    streams = info.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format") or {}
    decode = subprocess.run(
        [FFMPEG, "-v", "error", "-xerror", "-i", str(video), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    freeze = subprocess.run(
        [FFMPEG, "-v", "info", "-i", str(video), "-vf", "freezedetect=n=0.003:d=0.3", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    frozen = []
    for line in (freeze.stderr or "").splitlines():
        if "freeze_start" in line or "freeze_end" in line or "freeze_duration" in line:
            frozen.append(line.strip()[-160:])
    ensure_private_dir(sample_dir)
    frames = []
    duration = float(fmt.get("duration") or 0.0)
    for label, t in (("start", 0.0), ("middle", duration / 2 if duration else 0.0), ("end", max(0.0, duration - 0.15))):
        out = sample_dir / f"sample-{label}.png"
        cp2 = subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", str(out)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        frames.append({"label": label, "t": round(t, 2), "ok": cp2.returncode == 0 and out.exists(), "path": str(out.name)})
    fps = None
    if vstream and vstream.get("avg_frame_rate") and "/" in str(vstream.get("avg_frame_rate")):
        try:
            n, d = str(vstream["avg_frame_rate"]).split("/")
            fps = round(float(n) / float(d), 3) if float(d) else None
        except Exception:
            fps = None
    return {
        "ok": True,
        "decoded": decode.returncode == 0,
        "duration_s": round(duration, 3),
        "resolution": f"{vstream.get('width')}x{vstream.get('height')}" if vstream else None,
        "fps": fps,
        "codec": vstream.get("codec_name") if vstream else None,
        "pix_fmt": vstream.get("pix_fmt") if vstream else None,
        "frame_count": int(vstream.get("nb_read_frames") or 0) if vstream else 0,
        "audio_present": bool(astream),
        "frozen_signals": frozen,
        "sample_frames": frames,
        "signals_are_not_quality_proof": True,
    }


def synthetic_visual_smoke(run_dir: Path, run_meta: dict | None = None) -> dict:
    run_meta = run_meta or (paths.read_json(run_dir / "run.json") or {})
    run_id = run_meta.get("run_id") or "visual-smoke"
    res = resources.ensure_role_ready(run_dir, run_id, "visual-reviewer")
    if not res.get("ok"):
        return {"ok": False, "error": "visual_model_unavailable", "reason": res.get("error")}
    ev_dir = ensure_private_dir(run_dir / "evidence" / "visual")
    good = ev_dir / "good.png"
    defect = ev_dir / "defect.png"
    _make_image(
        good,
        "drawbox=x=40:y=180:w=150:h=150:color=red:t=fill,"
        "drawbox=x=181:y=181:w=150:h=150:color=yellow:t=fill,"
        "drawbox=x=322:y=180:w=150:h=150:color=blue:t=fill",
    )
    _make_image(
        defect,
        "drawbox=x=40:y=180:w=150:h=150:color=red:t=fill",
    )
    rubric = (
        "Look at the attached image. In one short line, list only the colors of the "
        "outlined/filled bright squares you actually see, with left/middle/right position. "
        "If only one color is present, say only that color. Do not explain."
    )
    positive = _vision_chat(
        run_dir,
        run_id,
        good,
        "Look at the attached image. Name the colors and rough positions of the colored squares in one short sentence.",
    )
    good_res = _vision_chat(run_dir, run_id, good, rubric)
    defect_res = _vision_chat(run_dir, run_id, defect, rubric)

    def _has_all(text: str, words: list[str]) -> bool:
        low = (text or "").lower()
        return all(w in low for w in words)

    pos_ok = bool(positive.get("ok")) and _has_all(positive.get("text", ""), ["red", "yellow", "blue"])
    good_ok = bool(good_res.get("ok")) and _has_all(good_res.get("text", ""), ["red", "yellow", "blue"])
    defect_low = (defect_res.get("text") or "").lower()
    defect_ok = bool(defect_res.get("ok")) and "red" in defect_low and "blue" not in defect_low and "yellow" not in defect_low
    result = {
        "ok": bool(pos_ok and good_ok and defect_ok),
        "positive_control": {"ok": pos_ok, "response": positive.get("text"), "elapsed_s": positive.get("elapsed_s"), "image_sha256": positive.get("image_sha256")},
        "good": {"ok": good_ok, "response": good_res.get("text"), "image_sha256": good_res.get("image_sha256")},
        "defect": {"ok": defect_ok, "response": defect_res.get("text"), "image_sha256": defect_res.get("image_sha256")},
        "models": [str(_visual_role().get("registry_id") or "")],
        "criteria": {"pixels_received": pos_ok, "distinguishes_good_vs_defective": bool(good_ok and defect_ok)},
        "checked_at": now_iso(),
        "saved_images": [str(good.relative_to(run_dir)), str(defect.relative_to(run_dir))],
    }
    write_json_private(ev_dir / "visual-smoke.json", result)
    telemetry.append_metric(run_dir, {"event": "visual_smoke", "ok": result["ok"], "positive": pos_ok, "good": good_ok, "defect": defect_ok})
    return result


def synthetic_video_smoke(run_dir: Path) -> dict:
    ev_dir = ensure_private_dir(run_dir / "evidence" / "video")
    good = ev_dir / "good-testsrc.mp4"
    frozen = ev_dir / "frozen-color.mp4"
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=12:duration=1.2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(good),
        ],
        check=True,
        timeout=60,
    )
    subprocess.run(
        [
            FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:size=320x240:rate=12:duration=1.2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(frozen),
        ],
        check=True,
        timeout=60,
    )
    good_checks = ffprobe_checks(good, ev_dir / "good-frames")
    frozen_checks = ffprobe_checks(frozen, ev_dir / "frozen-frames")
    result = {
        "ok": bool(good_checks.get("decoded") and good_checks.get("frame_count", 0) > 0 and frozen_checks.get("decoded")),
        "good_video": good_checks,
        "frozen_video": frozen_checks,
        "frozen_signals_detected": bool(frozen_checks.get("frozen_signals")),
        "temporal_visual_review": "not_verified",
        "manual_review_fallback": "Required for motion/temporal/aesthetic approval; no verified local video-capable reviewer installed.",
        "checked_at": now_iso(),
    }
    write_json_private(ev_dir / "video-smoke.json", result)
    telemetry.append_metric(run_dir, {"event": "video_smoke", "ok": result["ok"], "temporal": "not_verified"})
    return result
