"""CLI entry point. The same commands work in a shell and in a Paradev terminal."""

from __future__ import annotations

import argparse
import json
import math
import secrets
import sys
from pathlib import Path

from .clean import Cleaner
from .config import load_lab_config, load_models, validate_lab_config, validate_models
from .doctor import Doctor
from .import_export import ImportError_, SourceSelection, export_run, import_source
from .journal import Journal
from .paths import LabPaths, ContainmentError, atomic_write, validate_run_id
from .policy import Policy
from .sandbox import Sandbox, SandboxUnavailable
from .state import Task, TaskState
from .ai_runtime import require_ai_ready
from .media import MediaError, approve_output
from .supervisor import RunBlocked, RunSpec, Supervisor

EXIT_OK = 0
EXIT_BLOCKED = 2
EXIT_UNVERIFIED = 3
EXIT_USAGE = 64


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nightshift", description="Isolated autonomous coding lab")
    sub = parser.add_subparsers(dest="command", required=True)
    submit = sub.add_parser('submit', help='accept a reviewed task list from stdin and run in isolation')
    submit.add_argument('--source', required=True)
    submit.add_argument('--hours', type=float, default=8)
    submit.add_argument('--harness', choices=['opencode', 'pi', 'offline'], default='opencode')
    submit.add_argument('--model', default='deepseek')
    submit.add_argument('--media-approval',
                        help='controller-owned JSON with services and references for this run')
    submit.set_defaults(orchestrator='hats', include_dirty=False, include_untracked=False)
    sub.add_parser('list', help='show recent submissions for a cross-agent handoff')
    doctor = sub.add_parser('doctor', help='preflight; exits non-zero unless isolation is verified')
    doctor.add_argument('--runtime', action='store_true',
                        help='also require a disposable probe under actual user-scope limits')
    setup = sub.add_parser("setup", help="create lab-owned directories and manifest")
    setup.add_argument("--dry-run", action="store_true")
    init = sub.add_parser("init", help="import a filtered source copy")
    init.add_argument("--source", required=True)
    init.add_argument("--spec", required=True)
    init.add_argument("--run-id", required=True)
    init.add_argument("--include-untracked", action="store_true")
    init.add_argument("--include-dirty", action="store_true")
    run = sub.add_parser("run", help="start an unattended run; fails closed without verified isolation")
    run.add_argument("--run-id", required=True)
    run.add_argument("--harness", default="opencode")
    run.add_argument("--orchestrator", default="hats")
    run.add_argument("--model", default="deepseek")
    run.add_argument("--hours", type=float, default=8.0)
    for name in ("status", "logs", "stop", "export"):
        command = sub.add_parser(name)
        command.add_argument("--run-id", required=True)
    resume = sub.add_parser("resume", help="resume from trusted state; fails closed without verified isolation")
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--harness", default="opencode")
    resume.add_argument("--orchestrator", default="hats")
    resume.add_argument("--model", default="deepseek")
    resume.add_argument("--hours", type=float, default=8.0)
    review = sub.add_parser('record-review', help='record post-run playback or explicit owner verdict')
    for key in ('run-id','card','take','sha256','stage','result','note'):
        review.add_argument('--'+key, required=True)
    approve = sub.add_parser('approve-media', help='approve one fresh run output directory and references')
    approve.add_argument('--run-id', required=True)
    approve.add_argument('--output-dir', required=True)
    approve.add_argument('--services', default='')
    approve.add_argument('--references', help='JSON file with name/path/sha256 reference list')
    clean = sub.add_parser("clean", help="preview or remove only lab-owned resources")
    clean.add_argument("--run-id")
    clean.add_argument("--all", action="store_true")
    clean.add_argument("--dry-run", action="store_true")
    clean.add_argument("--yes", action="store_true")
    clean.add_argument('--token')
    return parser


def cmd_doctor(args) -> int:
    report = Doctor(LabPaths()).run(runtime=args.runtime)
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["exit_code"])


def cmd_setup(args) -> int:
    paths = LabPaths()
    plan = {
        "root": str(paths.root),
        "create": [str(paths.runtime), str(paths.runs)],
        "installs": [],
        "note": "no host installs, no global packages, no service changes",
    }
    if args.dry_run:
        print(json.dumps(plan, indent=2))
        return EXIT_OK
    paths.ensure()
    manifest = {
        "lab": "nightshift-lab",
        "root": str(paths.root),
        "resources": [
            {"kind": "runtime", "path": str(paths.runtime)},
            {"kind": "runs", "path": str(paths.runs)},
        ],
    }
    atomic_write(paths.manifest, json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))
    return EXIT_OK


class OfflineAdapter:
    """Explicit, model-free jobs; no fallback from a configured AI harness."""

    def command(self, task, workspace, env):
        if not task.argv:
            raise RuntimeError('offline jobs require argv')
        return list(task.argv)


def load_tasks(spec):
    plan = spec / 'tasks.json' if spec.is_dir() else spec
    if plan.is_symlink() or not plan.is_file():
        raise ValueError('expected a controller-owned tasks.json')
    return parse_tasks(json.loads(plan.read_text()))


def parse_tasks(items):
    if not isinstance(items, list) or not items:
        raise ValueError('expected a nonempty task list')
    tasks = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('invalid task')
        key, title = item.get('id'), item.get('title')
        checks, argv = item.get('acceptance'), item.get('argv', [])
        if (not isinstance(key, str) or not key.strip() or any(t.id == key for t in tasks)
                or not isinstance(title, str) or not title.strip()
                or not isinstance(checks, list) or not checks or not isinstance(argv, list)
                or not all(isinstance(s, str) and s.strip() and '\x00' not in s for s in checks + argv)):
            raise ValueError('expected unique id, title, acceptance commands and optional argv')
        validate_run_id(key)
        from .critic import policy
        tasks.append(Task(key, title, acceptance=tuple(checks), argv=tuple(argv),
                          review=policy(item.get('review',{}))))
    return tasks


def cmd_init(args) -> int:
    paths = LabPaths()
    validate_run_id(args.run_id)
    try:
        tasks = load_tasks(Path(args.spec))
    except (ValueError, OSError) as exc:
        print(json.dumps({'status': 'blocked', 'reason': str(exc)}))
        return EXIT_BLOCKED
    return initialize(args, paths, tasks)


def initialize(args, paths, tasks):
    run = paths.run(args.run_id)
    if run.exists() or run.is_symlink() or run.resolve() != run:
        print('expected a new, non-linked run directory')
        return EXIT_BLOCKED
    selection = SourceSelection(
        source=args.source,
        include_untracked=args.include_untracked,
        include_dirty=args.include_dirty,
    )
    run.mkdir(parents=True, mode=0o700)
    record = import_source(paths, args.run_id, selection)
    TaskState(paths, args.run_id).save(tasks)
    if args.command == 'init':
        print(json.dumps({key: record[key] for key in ("run_id", "source", "copied", "rejected")}, indent=2))
    return EXIT_OK


def cmd_submit(args):
    paths = LabPaths()
    if not 0 < args.hours <= 24 or not math.isfinite(args.hours):
        raise ValueError('expected a budget of at most 24 hours')
    data = sys.stdin.read(131073)
    if len(data) > 131072:
        raise ValueError('task list too large')
    tasks = parse_tasks(json.loads(data))
    if any(bool(t.argv) != (args.harness == 'offline') for t in tasks):
        raise ValueError('argv is required only for explicit offline tasks')
    # Refuse before copying a project into a runtime that cannot use it.
    sandbox = Sandbox(paths)
    sandbox.verify()
    if args.harness != 'offline':
        try:
            require_ai_ready(paths, sandbox, args.harness, args.model)
        except (RuntimeError, OSError, ContainmentError, ImportError_) as error:
            raise ValueError(f'isolated AI relay and harness not verified: {error}') from error
    args.run_id = 'ns-' + secrets.token_hex(8)
    if initialize(args, paths, tasks):
        return EXIT_BLOCKED
    if getattr(args, 'media_approval', None):
        plan_path = Path(args.media_approval)
        if plan_path.is_symlink() or not plan_path.is_file():
            raise ValueError('media approval file must be a regular file')
        plan = json.loads(plan_path.read_text(encoding='utf-8'))
        services = plan.get('services') or []
        references = plan.get('references') or []
        from .media import output_root
        approve_output(paths, args.run_id, str(output_root(paths) / args.run_id),
                       services, references)
    metadata = {k: getattr(args, k) for k in ('run_id', 'harness', 'hours', 'model')}
    metadata['source'] = str(Path(args.source).resolve())
    atomic_write(paths.run(args.run_id) / 'submission.json', json.dumps(metadata), mode=0o600)
    print(json.dumps(dict(metadata, status='prepared')), flush=True)
    return _start(args)


def cmd_list(args):
    paths = LabPaths()
    entries = []
    for path in paths.runs.glob('*/submission.json'):
        if path.resolve() != path or not path.is_file():
            continue
        entry = json.loads(path.read_text())
        entry['run_id'] = path.parent.name
        entry['tasks'] = [t.status for t in TaskState(paths, path.parent.name).load()]
        entry['stop_requested'] = (path.parent / 'STOP').exists()
        entries.append((path.stat().st_mtime_ns, entry))
    print(json.dumps([e for _, e in sorted(entries, key=lambda x: -x[0])[:20]]))
    return EXIT_OK


def _start(args, resume: bool = False) -> int:
    paths = LabPaths()
    submission = paths.run(args.run_id) / 'submission.json'
    if submission.exists():
        saved = json.loads(submission.read_text())
        args.harness, args.hours, args.model = saved['harness'], saved['hours'], saved['model']
    if args.harness not in ('opencode', 'pi', 'offline') or args.orchestrator not in ('hats', 'ralph'):
        return EXIT_USAGE
    offline = args.harness == 'offline'
    config = load_lab_config(paths, profile='autonomous', harness=None if offline else args.harness,
                             orchestrator=None if offline else args.orchestrator)
    problems = validate_lab_config(config)
    if not offline:
        models = load_models(paths)
        problems += validate_models(models)
        entry = (models.get('models') or {}).get(args.model) or {}
        config.data['harnesses']['model_alias'] = args.model
        config.data['harnesses']['model'] = entry.get('model_id') or args.model
    if problems:
        print(json.dumps({"status": "blocked", "problems": problems}, indent=2))
        return EXIT_BLOCKED
    if not offline:
        try:
            require_ai_ready(paths, Sandbox(paths), args.harness, args.model)
        except (RuntimeError, OSError, ContainmentError, ImportError_) as error:
            print(json.dumps({"status": "blocked", "reason": f"fresh AI gate failed: {error}"}))
            return EXIT_BLOCKED
    from .adapters.opencode import OpenCodeAdapter
    from .adapters.pi import PiAdapter

    spec = RunSpec(
        run_id=args.run_id,
        harness=args.harness,
        orchestrator=args.orchestrator,
        model=args.model,
        hours=args.hours,
    )
    if offline:
        adapter = OfflineAdapter()
    elif args.harness == 'pi':
        adapter = PiAdapter(paths, config, run_id=args.run_id)
    else:
        adapter = OpenCodeAdapter(paths, config)
    supervisor = Supervisor(paths, spec, config, adapter=adapter)
    result = supervisor.run(resume=resume)
    print(json.dumps({"status": result.status, "reason": result.reason}, indent=2))
    return EXIT_OK if result.status == 'complete' else EXIT_BLOCKED


def cmd_run(args) -> int:
    return _start(args)


def cmd_resume(args) -> int:
    return _start(args, resume=True)


def cmd_review(args):
    from .quality import record_review
    result = record_review(LabPaths(), args.run_id, args.card, args.take, args.sha256,
                           args.stage, args.result, args.note)
    print(json.dumps({'disposition': result}))
    return EXIT_OK


def cmd_status(args) -> int:
    paths = LabPaths()
    state = TaskState(paths, args.run_id)
    report_path = paths.run(args.run_id) / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    print(
        json.dumps(
            {
                "run_id": args.run_id,
                "report_status": report.get("status"),
                "visual": report.get("visual", {}),
                "tasks": [task.to_dict() for task in state.load()],
            },
            indent=2,
        )
    )
    return EXIT_OK


def cmd_logs(args) -> int:
    for entry in Journal(LabPaths(), args.run_id).tail(200):
        print(json.dumps(entry, sort_keys=True))
    return EXIT_OK


def cmd_stop(args) -> int:
    paths = LabPaths()
    atomic_write(paths.run(args.run_id) / "STOP", "stop requested\n")
    print(f"stop requested for {args.run_id}")
    return EXIT_OK


def cmd_export(args) -> int:
    summary = export_run(LabPaths(), args.run_id)
    print(json.dumps(summary, indent=2))
    return EXIT_OK


def cmd_approve_media(args) -> int:
    paths = LabPaths()
    services = [s.strip() for s in args.services.split(',') if s.strip()]
    references = []
    if args.references:
        ref_path = Path(args.references)
        if ref_path.is_symlink() or not ref_path.is_file():
            raise ValueError('references file must be a regular file')
        references = json.loads(ref_path.read_text(encoding='utf-8'))
    record = approve_output(paths, args.run_id, args.output_dir, services, references)
    print(json.dumps(record, indent=2, sort_keys=True))
    return EXIT_OK


def cmd_clean(args) -> int:
    paths = LabPaths()
    cleaner = Cleaner(paths)
    selection = [str(paths.run(args.run_id))] if args.run_id else None
    preview = cleaner.preview(selection, args.all)
    if args.dry_run or not args.yes:
        print(json.dumps(preview, indent=2))
        return EXIT_OK
    print(json.dumps(cleaner.clean(selection, args.all, confirm=True, token=args.token), indent=2))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        'submit': cmd_submit,
        'list': cmd_list,
        "doctor": cmd_doctor,
        "setup": cmd_setup,
        "init": cmd_init,
        "run": cmd_run,
        "status": cmd_status,
        "record-review": cmd_review,
        "logs": cmd_logs,
        "stop": cmd_stop,
        "resume": cmd_resume,
        "export": cmd_export,
        "approve-media": cmd_approve_media,
        "clean": cmd_clean,
    }
    try:
        if args.command in ('status', 'stop', 'logs', 'export', 'run', 'resume'):
            run = LabPaths().run(args.run_id)
            if run.resolve() != run or not (run / 'import.json').is_file():
                raise ValueError('unknown or linked run')
        return int(handlers[args.command](args))
    except (ImportError_, ContainmentError, SandboxUnavailable, MediaError, ValueError, OSError) as exc:
        print(json.dumps({'status': 'blocked', 'reason': str(exc)}))
        return EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
