"""Configuration loading for the nightshift lab.

Files are TOML (Python 3.11+ `tomllib`, standard library) so the lab has no
third-party dependency. The plan proposed YAML; the deviation is recorded in
docs/decisions.md.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import LabPaths, ContainmentError, canonical, require_within


class ConfigError(Exception):
    pass


def load_toml(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        raise ConfigError(f"missing config: {target}")
    with open(target, "rb") as handle:
        return tomllib.load(handle)


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


@dataclass(frozen=True)
class LabConfig:
    """Merged lab configuration: lab.toml + profile + harness + orchestrator."""

    data: dict[str, Any] = field(default_factory=dict)
    sources: tuple[str, ...] = ()

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, dotted: str) -> Any:
        value = self.get(dotted, None)
        if value is None:
            raise ConfigError(f"config key missing: {dotted}")
        return value

    def as_dict(self) -> dict[str, Any]:
        return dict(self.data)


def load_lab_config(
    paths: LabPaths,
    profile: str | None = None,
    harness: str | None = None,
    orchestrator: str | None = None,
) -> LabConfig:
    """Load lab.toml and merge the selected profile/harness/orchestrator."""
    base = load_toml(paths.config / "lab.toml")
    if base.get('lab', {}).get('root') == '.':
        base['lab']['root'] = str(paths.root)
    sources = [str(paths.config / "lab.toml")]
    if profile:
        overlay = load_toml(paths.config / "profiles" / f"{profile}.toml")
        base = _merge(base, overlay)
        sources.append(str(paths.config / "profiles" / f"{profile}.toml"))
    if harness:
        overlay = load_toml(paths.config / "harnesses" / harness / "harness.toml")
        base = _merge(base, overlay)
        sources.append(str(paths.config / "harnesses" / harness / "harness.toml"))
    if orchestrator:
        overlay = load_toml(
            paths.config / "orchestrators" / orchestrator / "orchestrator.toml"
        )
        base = _merge(base, overlay)
        sources.append(str(paths.config / "orchestrators" / orchestrator / "orchestrator.toml"))
    return LabConfig(data=base, sources=tuple(sources))


def load_models(paths: LabPaths) -> dict[str, Any]:
    """Model registry with measured values, never secrets."""
    return load_toml(paths.config / "models.toml")


def validate_models(models: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for name, entry in (models.get("models") or {}).items():
        if not isinstance(entry, dict):
            problems.append(f"model {name}: not a table")
            continue
        for key in ("engine", "endpoint", "model_id"):
            if not entry.get(key):
                problems.append(f"model {name}: missing {key}")
        if entry.get("cloud_fallback"):
            problems.append(f"model {name}: cloud fallback must be absent")
    return problems


def resolve_endpoint(paths: LabPaths, name: str) -> str:
    """Endpoint for a model alias, refusing anything non-loopback."""
    models = load_models(paths)
    entry = (models.get("models") or {}).get(name)
    if not isinstance(entry, dict):
        raise ConfigError(f"unknown model alias: {name}")
    endpoint = str(entry.get("endpoint") or "")
    if not endpoint.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        raise ConfigError(f"model {name}: endpoint is not loopback: {endpoint}")
    return endpoint


def validate_lab_config(config: LabConfig) -> list[str]:
    problems: list[str] = []
    for key in ("lab.name", "lab.root", "budgets.worker_memory_gib", "budgets.worker_cpus"):
        try:
            config.require(key)
        except ConfigError as error:
            problems.append(str(error))
    if config.get("lab.root") and not Path(str(config.get("lab.root"))).is_absolute():
        problems.append("lab.root must be absolute")
    return problems


def config_fingerprint(paths: LabPaths) -> dict[str, str]:
    """Read-only fingerprint of the lab's own config files."""
    from .paths import sha256_file

    result: dict[str, str] = {}
    for path in sorted(paths.config.rglob("*.toml")):
        try:
            result[str(path.relative_to(paths.root))] = sha256_file(path)
        except (OSError, ContainmentError):
            continue
    return result


__all__ = [
    "ConfigError",
    "LabConfig",
    "config_fingerprint",
    "load_lab_config",
    "load_models",
    "load_toml",
    "resolve_endpoint",
    "validate_lab_config",
    "validate_models",
]
