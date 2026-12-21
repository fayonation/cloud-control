"""Read-only Lina pilot diagnostics. Never authorizes a submission or release."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

HOME = Path.home()
WORK = HOME / "ai-workspace/workspaces/studio-lina-3h"
MEDIA = HOME / ".agents/scripts/media"
LAB = HOME / "ai-workspace/projects/studio-lab/src/studio"
REFS = {
    "front.png": "95295e00b2a77c461dfc0c9e7fd2f50162c0c78b229f8229586938fd9ba28d1d",
    "smile.png": "6d7ab79bb31c7246d23fe1e1fad541cbbf848a4d7064d25b4439ccd8686da438",
    "product-mix.webp": "b1fe7ab8ace33ced86531eb6ce97cb18fdf30df73a17de76f4c5d9e2fe280bac",
}


def digest(path):
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None


def probe(*args):
    try:
        result = subprocess.run(args, capture_output=True, timeout=30, check=True)
        obj = json.loads(result.stdout)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def manifest_faults(m):
    """Necessary edit conditions, not evidence that the pictured action occurred."""
    faults = []
    try:
        cuts = m["segments"]
        cursor = 0
        shots = set()
        for s in cuts:
            a, b = s["start_frame"], s["end_frame"]
            if type(a) is not int or type(b) is not int or a != cursor or b <= a:
                return ["invalid_frame_sequence"]
            cursor = b
            if s["kind"] == "clip":
                p = Path(s["path"])
                if p.is_absolute() or ".." in p.parts or p.suffix != ".mp4":
                    return ["invalid_clip_path"]
                shots.add(p)
        if cursor != 480 or cuts[-1]["kind"] != "endcard" or cuts[-1]["start_frame"] != 408:
            faults.append("need_single_72_frame_endcard")
        if any(s["kind"] != "clip" for s in cuts[:-1]) or not 8 <= len(shots)+1 == len(cuts) <= 10:
            faults.append("need_7_to_9_distinct_clips_plus_one_pack")
        cues = m["captions"]
        if len(cues) != len(m["voice_lines"]) or not cues:
            return faults + ["unpaired_cues"]
        end = 0
        for cue in cues:
            if not end <= cue["start"] < cue["end"] <= 20:
                faults.append("caption_collision_or_bounds")
                break
            end = cue["end"]
        if (cues[-1].get("persistent_cta") is not True or
                cues[-1]["text"] != "beldiwellness.com" or
                (cues[-1]["start"], cues[-1]["end"]) != (17, 20)):
            faults.append("persistent_domain_missing")
        masks = m.get("overlay_masks", {})
        if any(not masks.get(str(i), {}).get("platform") for i in range(408, 480)):
            faults.append("missing_cta_masks")
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        faults.append("malformed_manifest")
    return faults


def main():
    video = probe(HOME / ".local/bin/ai-video", "--list")
    cap = probe("local-model", "capacity", "--json")
    admission = probe("local-admit-client", "capacity")
    result = {
        "scope": "diagnostics only; no render or release permission",
        "production_default": video.get("production_default") if video.get("ok") else "unknown",
        "resident_health": [[r.get("id"), r.get("health")] for r in cap.get("residents", [])],
        "admission": admission.get("admission"),
        "reference_mismatches": [n for n, h in REFS.items() if digest(WORK / "refs" / n) != h],
        "installed_missing_or_different": [n for n in ("ai-request", "ai-film", "studio_phases.py")
                                          if not digest(MEDIA/n) or digest(MEDIA/n) != digest(LAB/n)],
        "scheduler_key_in_this_process": bool(os.getenv("STUDIO_RENDER_KEY_HEX")),
        "delivery_pin_present": Path("/etc/studio-lina-current.json").is_file(),
        "prior_manifest_faults": {},
    }
    for rel in ("templates/manifest.json", "scripts/va-manifest-v2.json", "scripts/vb-manifest-v2.json"):
        try:
            result["prior_manifest_faults"][rel] = manifest_faults(json.loads((WORK/rel).read_bytes()))
        except (OSError, ValueError):
            result["prior_manifest_faults"][rel] = ["unavailable"]
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
