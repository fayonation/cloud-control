from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

DEFAULT_MAX_CHARS = 2200  # roughly 300-500 tokens
EXCEPTION_MAX_CHARS = 6500  # bounded exception up to ~1500 tokens
REQUIRED_KEYS = {
    "task_id",
    "status",
    "summary",
    "changed_paths",
    "checks",
    "blockers",
    "decision_required",
    "artifact_refs",
}
ALLOWED_STATUS = {"review", "blocked", "failed"}
ALLOWED_CHECK_RESULTS = {"pass", "fail", "not_verified"}

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{8,}", re.I),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:api[_-]?key|password|passwd|secret|access[_-]?token)\b\s*[:=]\s*\S+"),
    re.compile(r"(?i)\b(?:x-bf-vk|authorization)\b\s*:\s*\S+"),
]
_PRIVATE_PATH_PATTERNS = [
    re.compile(r"(?<![\w:])/(?:home|Users|root|etc|var|tmp|opt|mnt|usr|proc|sys|run)(?:/|\b)"),
    re.compile(r"~[A-Za-z_][\w.-]*/"),
    re.compile(r"\b[A-Za-z]:\\"),
    re.compile(r"\b(?:\\Users\\|/Users/)"),
]


_PATH_TOKEN_RE = re.compile(
    r"(?<![\w:])(?:/(?:home|Users|root|etc|var|tmp|opt|mnt|usr|proc|sys|run)(?:/[^\s\"'`,;:)\]]*)?|~/[^\s\"'`,;:)\]]*|[A-Za-z]:\\[^\s\"'`,;:)\]]*)"
)


class ReportError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _redact_paths(text: str) -> str:
    return _PATH_TOKEN_RE.sub("[local-path]", text)


def _forbidden_code(text: str) -> str | None:
    if "\x00" in text:
        return "null_byte"
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            return "secret_like_content"
    for pat in _PRIVATE_PATH_PATTERNS:
        if pat.search(text):
            return "absolute_private_path"
    return None


def extract_json_object(raw_text: str) -> Any:
    if not isinstance(raw_text, str):
        raise ReportError("malformed_not_text")
    text = raw_text.strip()
    if not text:
        raise ReportError("empty_report")
    if text.startswith("```"):
        # accept exactly one fenced block containing only JSON
        lines = text.splitlines()
        if len(lines) < 3 or not lines[0].startswith("```") or lines[-1].strip() != "```":
            raise ReportError("malformed_fence")
        text = "\n".join(lines[1:-1]).strip()
    try:
        obj = json.loads(text)
    except Exception:
        # Accept a final JSON object preceded by short worker prose, but require
        # the object to end the message (no uncontrolled text after it) and be
        # a single object candidate.
        decoder = json.JSONDecoder()
        candidates = []
        idx = text.find("{")
        while idx != -1:
            try:
                candidate, end = decoder.raw_decode(text, idx)
            except Exception:
                idx = text.find("{", idx + 1)
                continue
            if isinstance(candidate, dict) and not text[end:].strip():
                candidates.append(candidate)
                break
            idx = text.find("{", idx + 1)
        if len(candidates) != 1:
            raise ReportError("malformed_json") from None
        obj = candidates[0]
        if not isinstance(obj, dict):
            raise ReportError("report_not_object")
        return obj
    if not isinstance(obj, dict):
        raise ReportError("report_not_object")
    return obj


def _check_text_field(value: Any, field: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ReportError(f"invalid_{field}")
    s = value.strip()
    if not s or len(s) > max_len:
        raise ReportError(f"invalid_{field}")
    if "\x00" in s or any(pat.search(s) for pat in _SECRET_PATTERNS):
        raise ReportError(f"forbidden_{field}:secret_like_content")
    # Redact absolute private/container paths instead of rejecting an otherwise
    # valid bounded report; no raw local path is passed to cloud.
    s = _redact_paths(s).strip()
    if not s:
        raise ReportError(f"invalid_{field}")
    if len(s) > max_len:
        raise ReportError(f"invalid_{field}")
    return s


def _validate_relative_path(value: Any, target_root: Path) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise ReportError("invalid_changed_path")
    s = value.strip().replace("\\", "/")
    if s.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", s):
        raise ReportError("forbidden_changed_path_absolute")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ReportError("forbidden_changed_path_escape")
    rel = "/".join(parts)
    if not rel:
        raise ReportError("invalid_changed_path")
    target = target_root.resolve()
    resolved = (target / rel).resolve()
    try:
        resolved.relative_to(target)
    except ValueError:
        raise ReportError("forbidden_changed_path_escape") from None
    return rel


def validate_report(
    raw_text: str,
    task: dict,
    ledger: dict,
    target_root: Path,
) -> dict:
    """Validate a worker report locally without any paid model call.

    Returns {"ok": True, "report": sanitized_dict} or
    {"ok": False, "errors": ["code", ...]}. Rejected content is never echoed.
    """
    max_chars = EXCEPTION_MAX_CHARS if task.get("report_exception") else DEFAULT_MAX_CHARS
    errors: list[str] = []
    if not isinstance(raw_text, str) or not raw_text.strip():
        return {"ok": False, "errors": ["empty_report"]}
    if len(raw_text) > max_chars:
        return {"ok": False, "errors": ["report_oversize"]}
    try:
        obj = extract_json_object(raw_text)
    except ReportError as exc:
        return {"ok": False, "errors": [exc.code]}

    missing = sorted(REQUIRED_KEYS - set(obj))
    extra = sorted(set(obj) - REQUIRED_KEYS)
    if missing:
        return {"ok": False, "errors": ["missing_field:" + k for k in missing]}
    if extra:
        return {"ok": False, "errors": ["unexpected_field"]}

    if obj.get("task_id") != task["id"]:
        return {"ok": False, "errors": ["task_id_mismatch"]}
    if obj.get("status") not in ALLOWED_STATUS:
        return {"ok": False, "errors": ["invalid_status"]}

    try:
        summary = _check_text_field(obj.get("summary"), "summary", max_chars)
    except ReportError as exc:
        return {"ok": False, "errors": [exc.code]}

    changed_raw = obj.get("changed_paths")
    if not isinstance(changed_raw, list) or len(changed_raw) > 100:
        return {"ok": False, "errors": ["invalid_changed_paths"]}
    changed_paths: list[str] = []
    for item in changed_raw:
        try:
            changed_paths.append(_validate_relative_path(item, target_root))
        except ReportError as exc:
            return {"ok": False, "errors": [exc.code]}

    checks_raw = obj.get("checks")
    if not isinstance(checks_raw, list) or len(checks_raw) > 20:
        return {"ok": False, "errors": ["invalid_checks"]}
    known_artifacts = set((ledger.get("artifacts") or {}).keys())
    checks: list[dict] = []
    for item in checks_raw:
        if not isinstance(item, dict) or set(item) != {"name", "result", "evidence"}:
            return {"ok": False, "errors": ["invalid_check_entry"]}
        name = item.get("name")
        result = item.get("result")
        evidence = item.get("evidence")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            return {"ok": False, "errors": ["invalid_check_name"]}
        bad = _forbidden_code(name)
        if bad:
            return {"ok": False, "errors": [f"forbidden_check_name:{bad}"]}
        if result not in ALLOWED_CHECK_RESULTS:
            return {"ok": False, "errors": ["invalid_check_result"]}
        if evidence not in (None, ""):
            if not isinstance(evidence, str) or evidence not in known_artifacts:
                return {"ok": False, "errors": ["unknown_evidence_ref"]}
        if result == "pass" and not evidence:
            return {"ok": False, "errors": ["missing_evidence_ref"]}
        checks.append({"name": name.strip(), "result": result, "evidence": evidence or None})

    blockers_raw = obj.get("blockers")
    if not isinstance(blockers_raw, list) or len(blockers_raw) > 10:
        return {"ok": False, "errors": ["invalid_blockers"]}
    blockers: list[str] = []
    for item in blockers_raw:
        try:
            blockers.append(_check_text_field(item, "blocker", 300))
        except ReportError as exc:
            return {"ok": False, "errors": [exc.code]}

    decision = obj.get("decision_required")
    if decision is not None:
        try:
            decision = _check_text_field(decision, "decision_required", 500)
        except ReportError as exc:
            return {"ok": False, "errors": [exc.code]}

    refs_raw = obj.get("artifact_refs")
    if not isinstance(refs_raw, list) or len(refs_raw) > 20 or any(not isinstance(x, str) for x in refs_raw):
        return {"ok": False, "errors": ["invalid_artifact_refs"]}
    for ref in refs_raw:
        if ref not in known_artifacts:
            return {"ok": False, "errors": ["unknown_artifact_ref"]}

    if obj.get("status") in {"blocked", "failed"} and not (blockers or decision):
        return {"ok": False, "errors": ["missing_blocker_reason"]}

    if errors:
        return {"ok": False, "errors": errors}
    return {
        "ok": True,
        "report": {
            "task_id": task["id"],
            "status": obj["status"],
            "summary": summary,
            "changed_paths": changed_paths,
            "checks": checks,
            "blockers": blockers,
            "decision_required": decision,
            "artifact_refs": refs_raw,
        },
    }
