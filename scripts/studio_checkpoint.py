"""Local, single-flight Studio checkpoint. Never starts/resumes a Cloud Control run."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

HOME = Path.home()
ROOT = Path(__file__).resolve().parents[1]
CLI = HOME / ".opencode/bin/opencode"
DEV = HOME / "ai-workspace/workspaces/studio-quality"
QWEN = "qwen4-35b-a3b-nvfp4-basalt-ram"
NEMO = "nemochonk-nano-95b-a7b-compact"


def read(*cmd):
    return json.loads(subprocess.check_output(cmd, timeout=20, stderr=subprocess.DEVNULL))


def classify(session, latest):
    times = session["time"]
    if times.get("busy", 0) >= times.get("idle", 0) or latest.get("type") != "idle":
        return "busy"
    if latest.get("outcome") != "failed":
        return "idle"
    err = latest.get("error") or {}
    if err.get("status") in (429, 500, 502, 503, 504) or re.search(
            r"quota|rate.limit|usage.limit|provider.unavailable", err.get("message", ""), re.I):
        return "provider_failure"
    return "hold"


def tick(sid):
    if not re.fullmatch(r"ses_[a-zA-Z0-9]+", sid):
        raise ValueError("invalid session")
    base = "/api/session/" + sid
    session = read(CLI, "api", "get", base)["data"]
    latest = read(CLI, "api", "get", base + "/message?order=desc&limit=1")["data"][0]
    state = classify(session, latest)
    if state != "provider_failure":
        return state
    folder = ROOT / "runs/_state" / ("checkpoint-" + sid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (folder / "STOP").exists():
            return "stopped"
        marker = folder / "last.json"
        previous = json.loads(marker.read_text()) if marker.exists() else {}
        if previous.get("message") == latest["id"] and not previous.get("notified"):
            if time.time() - previous["at"] < 1800:
                return "waiting_for_provider"
            previous["notified"] = True
            marker.write_text(json.dumps(previous))
            subprocess.run([CLI, "api", "post", base + "/prompt", "--data", json.dumps({
                "delivery": "queue",
                "text": "Provider recovery checkpoint: inspect local Studio review evidence under runs/_state/checkpoint-" + sid
                        + ". Resume approved Studio repairs only from verified state. Never restart a paused mission or reset the three-hour budget."
            })], check=True, timeout=20, stdout=subprocess.DEVNULL)
            return "recovery_requested"
        if previous.get("message") == latest["id"]:
            return "already_handled"
        if previous.get("notified") and previous.get("attempts", 0) >= 2:
            return "provider_retry_exhausted"
        if time.time() - previous.get("at", 0) < 1800:
            return "cooldown"
        for path in (ROOT / "runs").glob("hy-*/run.json"):
            run = json.loads(path.read_text())
            if (run.get("notify_session") == sid or run.get("target_path") == str(DEV)) and run.get("status") in ("created", "running"):
                return "supervisor_owns_work"
        cap = read(HOME / ".local/bin/gatekeeper-client", "capacity")
        gate = cap["admission"]
        if gate["gate"] != "running" or gate["active_slots"] or gate["queued"] or cap.get("stale"):
            return "admission_busy"
        ids = [r["id"] for r in read(HOME / ".local/bin/local-model", "capacity", "--json")["residents"]]
        if ids not in ([QWEN], [NEMO]):
            return "resident_unavailable"
        stamp = int(time.time())
        # Claim before any side effect. A crash requires reconciliation, never replay.
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": stamp, "message": latest["id"], "resident": ids[0],
                                   "attempts": previous.get("attempts", 0) + 1}))
        tmp.replace(marker)
        if ids == [NEMO]:
            # Direct, auto-admitted local inference only; no agent tool loop.
            source = (DEV / "screenplay.py").read_text()
            packet = "Review this gate for one unearned pass. Give a concrete failing test and repair. " + source[source.index("def rounds"):][:4300]
            result = subprocess.run([sys.executable, "-B", DEV / "review-tools/nemochonk_review.py",
                                     "--text", packet, "--out", folder / f"{stamp}.json"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=200)
        else:
            # The gateway admits the bounded model stream; no model transition.
            from urllib.request import Request, urlopen
            key = (HOME / ".local/share/bifrost-local/app-keys/opencode-local-llama.key").read_text().strip()
            packet = ("Propose one focused Python regression test for a false acceptance. "
                      "Return JSON with test and reason only. No shell, deployment or tool calls.\n"
                      + (DEV / "studio_cycle.py").read_text()[-5000:])
            req = Request("http://127.0.0.1:18078/v1/chat/completions",
                          data=json.dumps(dict(model="bifrost--"+QWEN, max_tokens=1600,
                                               messages=[dict(role="user", content=packet)])).encode(),
                          headers={"Content-Type":"application/json","x-bf-vk":key})
            with urlopen(req, timeout=180) as response:
                report = json.loads(json.load(response)["choices"][0]["message"]["content"])
            if set(report) != {"test", "reason"} or not all(isinstance(s,str) and s.strip() for s in report.values()):
                return "invalid_local_review"
            with (folder / f"{stamp}.json").open("x") as stream:
                json.dump(report, stream)
            return "local_test_proposed"
        return "local_review_saved" if result.returncode == 0 else "local_review_failed"


if __name__ == "__main__":
    os.umask(0o077)
    print(tick(sys.argv[1]))
