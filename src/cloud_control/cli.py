from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

from . import alerts, budget, controller, media_gate, paths, preflight, rendering, resources, snapshot, visual, watchdog_daemon
from .paths import CONFIG_DIR, OPENCODE_DIR, PILOT_ROOT, ensure_private_dir, read_json, resolve_run_dir


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def _resolve_handoff_flag(args, caps: dict) -> bool:
    """Explicit flag wins; otherwise default on for continuous-loop profiles."""
    if getattr(args, "allow_model_handoff", None) is True:
        return True
    if getattr(args, "no_model_handoff", None) is True:
        return False
    return bool(caps.get("continuous_loop"))


def _fmt_cap(value) -> str:
    """Render a cap with its explicit semantics: '28800 (bounded)', '0 (disabled)', 'unmetered'."""
    semantics = budget.cap_semantics(value)
    if semantics == "unmetered":
        return "unmetered"
    return f"{value} ({semantics})"


def _resolve_notify_session(flag_value: str | None) -> str | None:
    """Origin-session capture: explicit flag, then env fallbacks."""
    for candidate in (flag_value, os.environ.get("CLOUD_CONTROL_ORIGIN_SESSION"), os.environ.get("OPENCODE_SESSION_ID")):
        value = str(candidate or "").strip()
        if value.startswith("ses_"):
            return value
    return None


def cmd_run(args) -> int:
    target = Path(args.target).expanduser().resolve()
    if not target.is_dir():
        print(f"error: target workspace not found: {target}", file=sys.stderr)
        return 2
    profile = args.budget_profile or ("long_session" if args.hours is not None else "first_trial")
    try:
        caps = budget.load_profile(profile)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    max_hours = caps.get("max_hours")
    if max_hours is None and isinstance(caps.get("wall_seconds"), (int, float)):
        max_hours = float(caps["wall_seconds"]) / 3600.0
    if args.hours is not None:
        if not math.isfinite(args.hours) or args.hours <= 0 or args.hours > 24:
            print("error: --hours must be greater than 0 and at most 24", file=sys.stderr)
            return 2
        if isinstance(max_hours, (int, float)) and args.hours > float(max_hours) + 1e-9:
            print(
                f"error: --hours {args.hours:g} exceeds budget profile {profile} max {float(max_hours):g}h",
                file=sys.stderr,
            )
            return 2
        caps["hours"] = args.hours
        caps["wall_seconds"] = int(round(args.hours * 3600))
        if profile == "long_session":
            # A continuous worker loop needs local worker time across the full
            # requested window; keep cloud spend/attempt caps unchanged.
            caps["local_gpu_seconds"] = max(int(caps.get("local_gpu_seconds") or 0), int(round(args.hours * 3600)))
    else:
        caps.setdefault("hours", round(float(caps.get("wall_seconds") or 0) / 3600.0, 3))
    if args.cloud_usd is not None:
        caps["cloud_usd"] = args.cloud_usd
    if args.cloud_attempts is not None:
        caps["cloud_attempts"] = args.cloud_attempts
    if args.wall_seconds is not None:
        caps["wall_seconds"] = args.wall_seconds
        caps["hours"] = round(float(args.wall_seconds) / 3600.0, 3)
    if args.local_gpu_seconds is not None:
        caps["local_gpu_seconds"] = args.local_gpu_seconds
    orch_cfg = (controller.load_roles().get("cloud") or {}).get(args.orchestrator) or {}
    if not orch_cfg:
        print("error: unknown orchestrator", file=sys.stderr)
        return 2
    prompt = args.prompt or (
        "Use the cloud_control tools to inspect the ledger, delegate every queued task, "
        "run checks, and close only passing tasks. Report the final task states briefly."
    )
    if args.dry_run:
        notify_session = _resolve_notify_session(args.notify_session)
        allow_handoff = _resolve_handoff_flag(args, caps)
        requires_render = rendering.job_requires_rendering(prompt, args.requires_rendering)
        print("Cloud Control activation (dry-run)")
        print("Team: cloud-control")
        print(f"Orchestrator: {args.orchestrator} ({orch_cfg.get('route')})")
        print(f"Run ID: {paths.new_run_id()}")
        print(f"Budget profile: {profile}")
        print(
            f"Budget: cloud_usd<={caps.get('cloud_usd')} cloud_attempts<={caps.get('cloud_attempts')} "
            f"wall_seconds<={caps.get('wall_seconds')} local_gpu_seconds<={_fmt_cap(caps.get('local_gpu_seconds'))} "
            f"renders<={_fmt_cap(caps.get('renders'))}"
        )
        print(f"Hours: {caps.get('hours')} (profile max {max_hours}h)")
        print(f"Target: {target}")
        print(f"Pilot: {PILOT_ROOT}")
        print(f"Model handoff: {'managed switch allowed' if allow_handoff else 'fail-closed on foreign resident'}")
        print(f"Rendering: {'required (managed route)' if requires_render else 'not required'}")
        print(f"Watchdog: {'enabled' if not args.no_watchdog else 'disabled (--no-watchdog)'}")
        print(f"Origin-session alerts: {notify_session or 'none (file/desktop only)'}")
        if args.host_access:
            print("Host access: approved host-level mode enabled for workers")
        return 0
    task_specs = None
    media_contracts = None
    if args.task_file:
        try:
            task_specs = json.loads(Path(args.task_file).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"error: cannot read task file: {type(exc).__name__}", file=sys.stderr)
            return 2
    if args.media_contracts_file:
        try:
            media_contracts = json.loads(Path(args.media_contracts_file).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"error: cannot read media contracts file: {type(exc).__name__}", file=sys.stderr)
            return 2
    notify_session = _resolve_notify_session(args.notify_session)
    try:
        run_dir, meta = controller.create_run(
            target,
            prompt,
            orchestrator=args.orchestrator,
            caps=caps,
            task_specs=task_specs,
            run_id=args.run_id,
            host_access=args.host_access,
            notify_session=notify_session,
            allow_model_handoff=_resolve_handoff_flag(args, caps),
            watchdog_enabled=not args.no_watchdog,
            requires_rendering=args.requires_rendering,
            media_contracts=media_contracts,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print("Cloud Control activation")
    print("Team: cloud-control")
    print(f"Orchestrator: {meta['orchestrator']['name']} ({meta['orchestrator']['route']})")
    print(f"Run ID: {meta['run_id']}")
    print(f"Budget profile: {profile}")
    print(
        f"Budget: cloud_usd<={caps.get('cloud_usd')} cloud_attempts<={caps.get('cloud_attempts')} "
        f"wall_seconds<={caps.get('wall_seconds')} local_gpu_seconds<={_fmt_cap(caps.get('local_gpu_seconds'))} "
        f"renders<={_fmt_cap(caps.get('renders'))}"
    )
    print(f"Hours: {meta.get('hours')} deadline={meta.get('deadline_at')}")
    print(f"Target: {meta['target_path']}")
    print(f"Pilot: {PILOT_ROOT}")
    print(f"Model handoff: {'managed switch allowed' if meta.get('allow_model_handoff') else 'fail-closed on foreign resident'}")
    print(f"Rendering: {'required (managed route)' if meta.get('requires_rendering') else 'not required'}")
    # Readiness summary before any cloud spend (R1/R6.5): deterministic
    # preflight + alert/watchdog status. Zero cloud attempts consumed.
    if meta.get("requires_rendering"):
        print("Render preflight runs under supervisor lock with resident restoration.")
        pf_report = None
    else:
        pf_report = preflight.run_preflight(run_dir=run_dir, run_meta=meta, recover=True)
        print(f"Preflight: {pf_report.get('state')} ({len(pf_report.get('checks') or [])} capabilities checked)")
        for line in preflight.summarize_report(pf_report).splitlines():
            print("  " + line)
    channels = alerts.alert_channels_available(meta)
    print(f"Watchdog: {'enabled' if (meta.get('watchdog') or {}).get('enabled', True) else 'disabled'}; alerts: audit file + desktop={channels['desktop']} + origin chat={'yes' if channels['origin_chat'] else 'no'}")
    if meta.get("host_access"):
        print("Host access: approved host-level mode enabled for workers")
    sys.stdout.flush()
    try:
        result = controller.supervise_run(run_dir, prompt, orchestrator=args.orchestrator, preflight_report=pf_report)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Run status: {result['status']}")
    print(f"Summary: {run_dir / 'summary.md'}")
    for row in result["summary"]["tasks"]["rows"]:
        print(f"Task {row['task_id']}: {row['state']} (report={row.get('report_ref')}, evidence={','.join(row.get('evidence_refs') or []) or '-'})")
    return 0 if result["status"] == "completed" else 2


def cmd_status(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        meta = read_json(run_dir / "run.json") or {}
        out = controller.status_for_cloud(run_dir)
        out["local"] = {
            "target_path": meta.get("target_path"),
            "run_dir": str(run_dir),
            "orchestrator": meta.get("orchestrator"),
            "status": meta.get("status"),
            "warnings": meta.get("warnings"),
        }
        _print_json(out)
    else:
        print(controller.status_human(run_dir))
    return 0


def cmd_stop(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        res = controller.stop_run(run_dir)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _print_json(res)
    return 0


def cmd_resume(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        if args.dry_run:
            ledger = controller.LedgerStore(run_dir).read()
            print("Cloud Control resume (dry-run)")
            print(f"Run ID: {read_json(run_dir / 'run.json', {}).get('run_id')}")
            print("Checkpoint: " + json.dumps(controller.sanitized_checkpoint(ledger), sort_keys=True))
            return 0
        prompt = controller.prepare_resume(run_dir, user_prompt=args.prompt)
        print("Cloud Control resume")
        print(f"Run ID: {read_json(run_dir / 'run.json', {}).get('run_id')}")
        print("Team: cloud-control")
        sys.stdout.flush()
        result = controller.supervise_run(run_dir, prompt, orchestrator=args.orchestrator)
        print(f"Run status: {result['status']}")
        print(f"Summary: {run_dir / 'summary.md'}")
        return 0 if result["status"] == "completed" else 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_logs(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        for entry in controller.collect_logs(run_dir, tail=args.tail):
            print(json.dumps(entry, sort_keys=True))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_list(args) -> int:
    _print_json(controller.list_runs(limit=args.limit))
    return 0


def cmd_export(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        meta = read_json(run_dir / "run.json", {}) or {}
        target = Path(str(meta.get("target_path") or ""))
        if not str(meta.get("target_path") or "") or not target.is_dir():
            print("error: target workspace missing", file=sys.stderr)
            return 2
        res = snapshot.export_run(run_dir, target)
        _print_json(res)
        return 0 if res.get("ok") else 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_media_contract(args) -> int:
    """Trusted supervisor command: pin a media contract and its inputs."""
    try:
        run_dir = resolve_run_dir(args.run_id)
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        res = media_gate.issue_contract(run_dir, args.task_id, spec)
    except (Exception, SystemExit) as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2
    _print_json(res)
    return 0


def cmd_media_pin(args) -> int:
    """Trusted supervisor command: validate and pin one independent review."""
    try:
        run_dir = resolve_run_dir(args.run_id)
        res = media_gate.issue_pin(run_dir, args.task_id)
    except (Exception, SystemExit) as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2
    _print_json(res)
    return 0


def cmd_select_media(args) -> int:
    """Trusted supervisor command: select one completed exact media artifact."""
    try:
        run_dir = resolve_run_dir(args.run_id)
        res = media_gate.select_artifact(run_dir, args.task_id)
    except (Exception, SystemExit) as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2
    _print_json(res)
    return 0


def cmd_approve(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        res = controller.approve_task(run_dir, args.task_id, note=args.note or "")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _print_json(res)
    return 0 if res.get("ok") else 2


def cmd_report(args) -> int:
    try:
        run_dir = resolve_run_dir(args.run_id)
        summary = controller.finalize_existing_run(run_dir)
        if args.json:
            _print_json(summary)
        else:
            md = run_dir / "summary.md"
            print(md.read_text(encoding="utf-8") if md.exists() else controller.telemetry.render_summary_md(summary))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_doctor(args) -> int:
    checks = {}
    for name, path in {
        "opencode": paths.OPENCODE_BIN,
        "bwrap": Path("/usr/bin/bwrap"),
        "ffmpeg": Path("/usr/bin/ffmpeg"),
        "ffprobe": Path("/usr/bin/ffprobe"),
        "local-model": paths.LOCAL_MODEL_BIN,
        "gatekeeper-client": paths.LOCAL_ADMIT_BIN,
        "local_key_file": paths.LOCAL_KEY_PATH,
    }.items():
        checks[name] = {"path": str(path), "exists": path.exists(), "executable": os.access(path, os.X_OK)}
    roles = read_json(CONFIG_DIR / "roles.json", {})
    cfg_paths = [CONFIG_DIR / "roles.json", CONFIG_DIR / "budget.json", CONFIG_DIR / "rates.json", OPENCODE_DIR / "opencode.json"]
    secret_re = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
    secret_hits = []
    for p in cfg_paths:
        if p.exists():
            text = p.read_text(encoding="utf-8", errors="replace")
            if secret_re.search(text):
                secret_hits.append(p.name)
    agents = sorted(p.name for p in (OPENCODE_DIR / "agents").glob("*.md"))
    plugin_ok = (OPENCODE_DIR / "plugins" / "cloud-control-guard.ts").exists()
    local_list = resources._run([str(paths.LOCAL_MODEL_BIN), "list"], timeout=15)
    local_ids = set()
    for line in (local_list[1] or "").splitlines():
        if line.strip():
            local_ids.add(line.split()[0])
    local_roles = roles.get("local") or {}
    registry_ok = all((cfg.get("registry_id") in local_ids) for cfg in local_roles.values() if isinstance(cfg, dict))
    result = {
        "ok": bool(
            checks["opencode"]["executable"]
            and checks["bwrap"]["executable"]
            and checks["ffmpeg"]["executable"]
            and checks["ffprobe"]["executable"]
            and checks["local-model"]["executable"]
            and checks["gatekeeper-client"]["executable"]
            and checks["local_key_file"]["exists"]
            and not secret_hits
            and plugin_ok
            and registry_ok
        ),
        "pilot_root": str(PILOT_ROOT),
        "checks": checks,
        "agents": agents,
        "plugin_cloud_control_guard": plugin_ok,
        "secret_hits_in_config": secret_hits,
        "roles": {
            "cloud": {k: (v.get("route") if isinstance(v, dict) else None) for k, v in (roles.get("cloud") or {}).items()},
            "local": {k: {"route": v.get("route"), "registry_id": v.get("registry_id"), "registry_present": v.get("registry_id") in local_ids} for k, v in local_roles.items()},
        },
        "global_config_path": str(paths.HOME / ".config" / "opencode" / "opencode.json"),
        "note": "Doctor is read-only; no cloud call and no model switch.",
    }
    _print_json(result)
    return 0 if result["ok"] else 1


def cmd_cleanup_model(args) -> int:
    res = resources.cleanup_owned_model()
    _print_json(res)
    return 0 if res.get("ok") else 2


def cmd_preflight(args) -> int:
    """Standalone deterministic preflight (zero cloud attempts)."""
    target = Path(args.target).expanduser().resolve() if args.target else None
    run_dir = None
    run_meta = None
    if args.run_id:
        try:
            run_dir = resolve_run_dir(args.run_id)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        run_meta = read_json(run_dir / "run.json", {}) or {}
        if target is None:
            tp = run_meta.get("target_path")
            target = Path(tp) if tp else None
    prompt = args.prompt if args.prompt is not None else (run_meta or {}).get("prompt")
    report = preflight.run_preflight(
        run_dir=run_dir,
        run_meta=run_meta,
        target=target,
        prompt=prompt,
        requires_rendering=args.requires_rendering,
        session_dir=args.session_dir,
        recover=not args.no_recover,
    )
    if args.json:
        _print_json(report)
    else:
        print(f"Preflight: {report.get('state')} (run_ready={report.get('run_ready')})")
        print(preflight.summarize_report(report))
    return 0 if report.get("run_ready") else 2


def cmd_watchdog(args) -> int:
    """Run the independent watchdog loop (foreground; launcher spawns detached)."""
    try:
        run_dir = resolve_run_dir(args.run_id)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = watchdog_daemon.run_watchdog(
        run_dir,
        interval_s=args.interval,
        max_runtime_s=args.max_runtime,
        one_shot=args.one_shot,
    )
    _print_json(result)
    return 0


def cmd_restore_model(args) -> int:
    """Restore the owner's original resident model after a managed handoff."""
    from . import handoff

    if args.recover_stale:
        results = handoff.recover_stale()
        _print_json({"recovered_stale": results})
        return 0
    res = handoff.restore()
    _print_json(res)
    return 0 if res.get("ok") else 2


def cmd_visual_smoke(args) -> int:
    try:
        if args.run_id:
            run_dir = resolve_run_dir(args.run_id)
        else:
            target = Path("/tmp/opencode/cloud-control-visual-fixture")
            ensure_private_dir(target)
            run_dir, _ = controller.create_run(target, "synthetic visual and video verification", orchestrator="mimo", caps=budget.load_profile("setup_smoke"))
        meta = read_json(run_dir / "run.json") or {}
        vis = visual.synthetic_visual_smoke(run_dir, meta)
        video = visual.synthetic_video_smoke(run_dir)
        result = {"run_id": meta.get("run_id"), "run_dir": str(run_dir), "visual": vis, "video": video}
        if not args.no_finalize:
            def mutate(m):
                m["status"] = "verification"
            controller.update_run(run_dir, mutate)
            controller.finalize_existing_run(run_dir)
        _print_json(result)
        return 0 if vis.get("ok") and video.get("ok") else 2
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cloud-control", description="Cloud Control pilot controller")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="start a pilot run against a target workspace")
    r.add_argument("--target", required=True, help="approved target workspace directory")
    r.add_argument("--prompt", default=None, help="instruction for the cloud orchestrator")
    r.add_argument("--orchestrator", choices=["mimo", "hy4"], default="mimo")
    r.add_argument("--task-file", default=None, help="operator-approved JSON task list")
    r.add_argument("--media-contracts-file", default=None, help="operator-approved JSON mapping of task id to trusted media contract")
    r.add_argument("--budget-profile", default=None, help="budget profile (default first_trial; long_session when --hours is set)")
    r.add_argument("--hours", type=float, default=None, help="wall-clock hours budget (0 < H <= 24; long-session deadline)")
    r.add_argument("--host-access", action="store_true", help="approved host-level mode: expose Docker/Tailscale sockets to local workers and mount target at its real host path")
    r.add_argument("--cloud-usd", type=float, default=None)
    r.add_argument("--cloud-attempts", type=int, default=None)
    r.add_argument("--wall-seconds", type=float, default=None)
    r.add_argument("--local-gpu-seconds", type=float, default=None)
    r.add_argument("--run-id", default=None)
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--notify-session", default=None, help="origin OpenCode session id (ses_...) for critical run alerts; env fallbacks CLOUD_CONTROL_ORIGIN_SESSION / OPENCODE_SESSION_ID")
    r.add_argument("--no-watchdog", action="store_true", help="do not start the independent watchdog process")
    r.add_argument("--requires-rendering", action="store_true", default=None, help="declare the job needs managed local rendering (default: detected from the prompt)")
    handoff_group = r.add_mutually_exclusive_group()
    handoff_group.add_argument("--allow-model-handoff", action="store_true", default=None, help="allow managed local model handoff for this authorized job")
    handoff_group.add_argument("--no-model-handoff", action="store_true", default=None, help="forbid managed handoff; fail closed on a foreign resident (legacy behavior)")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="show a run's status")
    s.add_argument("--run-id", default=None)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    st = sub.add_parser("stop", help="stop a running pilot safely (pilot-owned process only)")
    st.add_argument("--run-id", default=None)
    st.set_defaults(func=cmd_stop)

    ap = sub.add_parser("approve", help="record an owner/operator decision and requeue a needs_approval task")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--note", default="")
    ap.set_defaults(func=cmd_approve)

    mc = sub.add_parser("media-contract", help="trusted supervisor: bind a media contract and input hashes to a queued task")
    mc.add_argument("--run-id", required=True)
    mc.add_argument("--task-id", required=True)
    mc.add_argument("--spec", required=True, help="private JSON contract spec file")
    mc.set_defaults(func=cmd_media_contract)

    mp = sub.add_parser("media-pin", help="trusted supervisor: validate and pin one complete independent media review")
    mp.add_argument("--run-id", required=True)
    mp.add_argument("--task-id", required=True)
    mp.set_defaults(func=cmd_media_pin)

    sm = sub.add_parser("select-media", help="trusted supervisor: select one completed exact media artifact")
    sm.add_argument("--run-id", required=True)
    sm.add_argument("--task-id", required=True)
    sm.set_defaults(func=cmd_select_media)

    rs = sub.add_parser("resume", help="resume a stopped/interrupted run by ID from the ledger checkpoint")
    rs.add_argument("--run-id", default="latest")
    rs.add_argument("--prompt", default=None)
    rs.add_argument("--orchestrator", choices=["mimo", "hy4"], default=None)
    rs.add_argument("--dry-run", action="store_true")
    rs.set_defaults(func=cmd_resume)

    rp = sub.add_parser("report", help="print/generate the run summary report")
    rp.add_argument("--run-id", default=None)
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(func=cmd_report)

    lg = sub.add_parser("logs", help="print a bounded sanitized local event tail for a run")
    lg.add_argument("--run-id", default=None)
    lg.add_argument("--tail", type=int, default=100)
    lg.set_defaults(func=cmd_logs)

    ls = sub.add_parser("list", help="list recent local lab runs")
    ls.add_argument("--limit", type=int, default=20)
    ls.set_defaults(func=cmd_list)

    ex = sub.add_parser("export", help="write a review-only workspace diff/export for a run")
    ex.add_argument("--run-id", default=None)
    ex.set_defaults(func=cmd_export)

    d = sub.add_parser("doctor", help="read-only pilot checks")
    d.set_defaults(func=cmd_doctor)

    c = sub.add_parser("cleanup-model", help="stop only the local model loaded by this pilot, if idle")
    c.set_defaults(func=cmd_cleanup_model)

    pf = sub.add_parser("preflight", help="deterministic readiness preflight (zero cloud attempts)")
    pf.add_argument("--target", default=None, help="target workspace to verify")
    pf.add_argument("--run-id", default=None, help="verify an existing run's capabilities")
    pf.add_argument("--prompt", default=None, help="job prompt for requirement detection")
    pf.add_argument("--requires-rendering", action="store_true", default=None, help="force rendering-requirement detection on")
    pf.add_argument("--session-dir", default=None, help="session working directory for the capability check")
    pf.add_argument("--no-recover", action="store_true", help="report only; do not attempt authorized recovery")
    pf.add_argument("--json", action="store_true")
    pf.set_defaults(func=cmd_preflight)

    wd = sub.add_parser("watchdog", help="run the independent run watchdog (foreground loop)")
    wd.add_argument("--run-id", required=True)
    wd.add_argument("--interval", type=float, default=30.0, help="seconds between checks")
    wd.add_argument("--max-runtime", type=float, default=None, help="exit after this many seconds")
    wd.add_argument("--one-shot", action="store_true", help="check once and exit")
    wd.set_defaults(func=cmd_watchdog)

    rm = sub.add_parser("restore-model", help="restore the owner's original resident model after a managed handoff")
    rm.add_argument("--recover-stale", action="store_true", help="restore obligations left by runs that are no longer active")
    rm.set_defaults(func=cmd_restore_model)

    v = sub.add_parser("visual-smoke", help="run synthetic local image + deterministic video QA")
    v.add_argument("--run-id", default=None)
    v.add_argument("--no-finalize", action="store_true")
    v.set_defaults(func=cmd_visual_smoke)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
