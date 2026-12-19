"""Brick 7 performance guards for the 8 GB Windows laptop.

Budgets (learning.md): idle UI+backend under ~600 MB, no heavy rendering,
thread caps at 4. This module only *measures and suggests* — it never kills
processes, never changes settings by itself, and unloads models only through
explicitly registered hooks when asked (or on critical pressure via
``maybe_unload_on_pressure``).
"""

from __future__ import annotations

import gc
from typing import Any, Callable

try:
    import psutil
except ImportError:  # Linux test env / minimal install
    psutil = None  # type: ignore

# Thresholds tuned for 8 GB total / ~5.85 GB usable.
THRESHOLDS = {
    "jet_rss_warn_mb": 600.0,    # idle budget from learning.md
    "jet_rss_critical_mb": 900.0,
    "sys_ram_warn_percent": 85.0,
    "sys_ram_critical_percent": 92.0,
    "cpu_warn_percent": 80.0,
    "cpu_critical_percent": 95.0,
    "fps_warn": 40.0,
    "fps_critical": 24.0,
}

DENSITY_ORDER = ("low", "medium", "high")
DENSITY_PARTICLES = {"low": 900, "medium": 1700, "high": 2600}


def collect_perf_snapshot(
    stats: dict[str, Any] | None = None,
    *,
    fps: float | None = None,
    density: str = "medium",
) -> dict[str, Any]:
    """Snapshot from injected stats (tools.collect_system_stats shape) or psutil."""
    if stats is None:
        stats = {}
        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                stats = {
                    "cpu_percent": round(float(psutil.cpu_percent(interval=0.1)), 1),
                    "ram_percent": round(float(vm.percent), 1),
                    "ram_total_mb": round(vm.total / (1024 * 1024), 0),
                    "jet_ram_mb": round(psutil.Process().memory_info().rss / (1024 * 1024), 1),
                }
            except Exception:
                stats = {}
    return {
        "cpu_percent": _f(stats.get("cpu_percent")),
        "sys_ram_percent": _f(stats.get("ram_percent")),
        "sys_ram_total_mb": _f(stats.get("ram_total_mb")),
        "jet_rss_mb": _f(stats.get("jet_ram_mb", stats.get("jet_rss_mb"))),
        "fps": _f(fps),
        "orb_density": density if density in DENSITY_ORDER else "medium",
        "measured": bool(stats),
    }


def _f(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def suggest_particle_density(snapshot: dict[str, Any]) -> str:
    """Auto-degrade suggestion only; applying it stays a user/settings action."""
    current = snapshot.get("orb_density") or "medium"
    fps, cpu, ram = snapshot.get("fps"), snapshot.get("cpu_percent"), snapshot.get("sys_ram_percent")
    critical = (
        (fps is not None and fps < THRESHOLDS["fps_critical"])
        or (cpu is not None and cpu >= THRESHOLDS["cpu_critical_percent"])
        or (ram is not None and ram >= THRESHOLDS["sys_ram_critical_percent"])
    )
    if critical:
        return "low"
    warn = (
        (fps is not None and fps < THRESHOLDS["fps_warn"])
        or (cpu is not None and cpu >= THRESHOLDS["cpu_warn_percent"])
        or (ram is not None and ram >= THRESHOLDS["sys_ram_warn_percent"])
    )
    if warn and current == "high":
        return "medium"
    if warn and current == "medium" and fps is not None and fps < 30:
        return "low"
    return current


def evaluate_perf(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Grade a snapshot ok/warn/critical with concrete, honest suggestions."""
    issues: list[str] = []
    level = "ok"

    def _grade(value: float | None, warn: float, critical: float, label: str, unit: str,
               invert: bool = False) -> None:
        nonlocal level
        if value is None:
            return
        bad_critical = value < critical if invert else value >= critical
        bad_warn = value < warn if invert else value >= warn
        if bad_critical:
            level = "critical"
            issues.append(f"{label} {value:.0f}{unit} (critical threshold {critical:.0f}{unit})")
        elif bad_warn:
            if level == "ok":
                level = "warn"
            issues.append(f"{label} {value:.0f}{unit} (warn threshold {warn:.0f}{unit})")

    _grade(snapshot.get("jet_rss_mb"), THRESHOLDS["jet_rss_warn_mb"],
           THRESHOLDS["jet_rss_critical_mb"], "JET RSS", " MB")
    _grade(snapshot.get("sys_ram_percent"), THRESHOLDS["sys_ram_warn_percent"],
           THRESHOLDS["sys_ram_critical_percent"], "System RAM", "%")
    _grade(snapshot.get("cpu_percent"), THRESHOLDS["cpu_warn_percent"],
           THRESHOLDS["cpu_critical_percent"], "CPU", "%")
    _grade(snapshot.get("fps"), THRESHOLDS["fps_warn"], THRESHOLDS["fps_critical"],
           "Orb FPS", "", invert=True)

    suggested = suggest_particle_density(snapshot)
    suggestions: list[str] = []
    if suggested != snapshot.get("orb_density"):
        suggestions.append(
            f"Lower orb density {snapshot.get('orb_density')} -> {suggested} "
            f"({DENSITY_PARTICLES[suggested]} particles) in Settings.")
    if (snapshot.get("jet_rss_mb") or 0) >= THRESHOLDS["jet_rss_warn_mb"]:
        suggestions.append("Unload idle local models (faster-whisper/Ollama) or restart the backend.")
    if (snapshot.get("sys_ram_percent") or 0) >= THRESHOLDS["sys_ram_warn_percent"]:
        suggestions.append("Close heavy apps; JET is budgeted for an 8 GB machine and will not kill anything itself.")
    return {"level": level, "issues": issues, "suggestions": suggestions,
            "suggested_orb_density": suggested, "snapshot": snapshot,
            "thresholds": dict(THRESHOLDS)}


# --- Model unload hooks -------------------------------------------------------
_UNLOAD_HOOKS: dict[str, Callable[[], Any]] = {}


def register_unload_hook(name: str, fn: Callable[[], Any]) -> None:
    _UNLOAD_HOOKS[str(name)] = fn


def unregister_unload_hook(name: str) -> None:
    _UNLOAD_HOOKS.pop(str(name), None)


def registered_unload_hooks() -> list[str]:
    return sorted(_UNLOAD_HOOKS)


def _default_hooks() -> dict[str, Callable[[], Any]]:
    """Lazily-bound hooks for models JET itself may have loaded."""
    def _unload_local_stt() -> bool:
        from core.voice import unload_local_stt_model  # heavy deps stay lazy

        return bool(unload_local_stt_model())

    def _unload_ollama() -> bool:
        return unload_ollama_model()

    return {"local_stt": _unload_local_stt, "ollama": _unload_ollama}


def unload_models(names: list[str] | None = None) -> dict[str, Any]:
    """Run unload hooks (registered + defaults). Failures are reported, not hidden."""
    hooks = {**_default_hooks(), **_UNLOAD_HOOKS}
    targets = names if names is not None else sorted(hooks)
    results: dict[str, Any] = {}
    for name in targets:
        fn = hooks.get(name)
        if fn is None:
            results[name] = {"ok": False, "error": "no unload hook registered"}
            continue
        try:
            results[name] = {"ok": True, "unloaded": bool(fn())}
        except Exception as exc:
            results[name] = {"ok": False, "error": str(exc)}
    gc.collect()
    return {"ok": all(r.get("ok") for r in results.values()), "results": results}


def unload_ollama_model(*, url: str | None = None, model: str | None = None,
                        _post: Callable[[str, dict[str, Any]], Any] | None = None) -> bool:
    """Ask local Ollama to drop the model (keep_alive=0). Localhost only."""
    if url is None or model is None:
        from core.config import load_config

        models_cfg = load_config().get("models", {})
        url = url or str(models_cfg.get("ollama_url", "http://localhost:11434"))
        model = model or str(models_cfg.get("ollama_model", "phi4-mini"))
    if not (url.startswith("http://localhost") or url.startswith("http://127.0.0.1")):
        raise ValueError(f"Refusing non-local Ollama URL: {url}")
    payload = {"model": model, "keep_alive": 0, "prompt": ""}
    if _post is not None:
        _post(f"{url.rstrip('/')}/api/generate", payload)
        return True
    import json as _json
    import urllib.request

    req = urllib.request.Request(
        f"{url.rstrip('/')}/api/generate",
        data=_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:  # noqa: S310 - localhost checked above
        resp.read()
    return True


def maybe_unload_on_pressure(evaluation: dict[str, Any]) -> dict[str, Any] | None:
    """Unload JET's own idle models only under critical pressure; else no-op."""
    if evaluation.get("level") != "critical":
        return None
    return unload_models()


def build_expanded_diagnostics(
    base: dict[str, Any] | None = None,
    *,
    stats: dict[str, Any] | None = None,
    fps: float | None = None,
    density: str = "medium",
    screen_status: dict[str, Any] | None = None,
    setup_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Diagnostics expansion: perf grading + screen/setup readiness on top of base."""
    snapshot = collect_perf_snapshot(stats, fps=fps, density=density)
    perf = evaluate_perf(snapshot)
    if screen_status is None:
        try:
            from core.screen import screen_capabilities

            screen_status = screen_capabilities()
        except Exception as exc:
            screen_status = {"error": str(exc)}
    if setup_status is None:
        try:
            from core.setup import setup_status as _setup_status

            setup_status = _setup_status()
        except Exception as exc:
            setup_status = {"error": str(exc)}
    return {
        "base_ok": bool((base or {}).get("ok", True)),
        "perf": perf,
        "screen": screen_status,
        "setup": setup_status,
        "unload_hooks": sorted({*_default_hooks(), *_UNLOAD_HOOKS}),
    }
