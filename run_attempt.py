#!/usr/bin/env python3
"""Optional refusal-router attempt launcher.

Launches one attempt through the OMP CLI with a sanitized cwd, a private
session directory, a fail-closed fallback overlay, and a minimal tool surface.
If bubblewrap (`bwrap`) is available and works, it is used to hide host session
stores; otherwise the launcher falls back to a direct `omp -p` launch unless
`--sandbox bwrap` was requested explicitly.

This helper is optional. The manual procedure in SKILL.md remains the
authoritative path and does not require this script, Python, or bubblewrap.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

THINKING_SUFFIXES = (
    ":off",
    ":minimal",
    ":low",
    ":medium",
    ":high",
    ":xhigh",
    ":max",
    ":auto",
    ":inherit",
)

ENV_STRIP_PREFIXES = ("PI_SESSION_", "PI_TOOL_", "PI_TOUCH_", "PI_TERMINAL_")
ENV_STRIP_EXACT = {"OMP_BASH_SESSION", "OMPCODE"}
RISKY_TOOLS = {"bash", "write", "edit", "task", "web_search", "web"}


def _print_err(message: str) -> None:
    print(f"refusal-router: {message}", file=sys.stderr)


def _die(message: str, code: int = 2) -> int:
    _print_err(message)
    return code


def _resolve(path_value: str, label: str) -> Path:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _find_omp(value: str) -> str | None:
    expanded = Path(value).expanduser()
    if os.sep in value or (os.altsep and os.altsep in value):
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return str(expanded.resolve())
        return None
    found = shutil.which(value)
    return found


def _bwrap_works(path: str) -> bool:
    try:
        completed = subprocess.run(
            [path, "--ro-bind", "/", "/", "--", "/bin/true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _model_base(model: str) -> str:
    base = model.strip()
    for suffix in THINKING_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _write_overlay(path: Path, model: str) -> None:
    base = _model_base(model)
    lines = [
        "retry:",
        "  modelFallback: false",
        "  fallbackChains:",
        "    default: []",
    ]
    if "/" in base and "," not in base:
        lines.append(f"    {json.dumps(base)}: []")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sanitized_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(ENV_STRIP_PREFIXES) or key in ENV_STRIP_EXACT:
            env.pop(key, None)
    return env


def _hidden_paths(trace_dir: Path, extra_hide: list[str], workspace: Path) -> tuple[list[Path], list[Path], list[Path]]:
    dirs: list[Path] = []
    files: list[Path] = []
    missing_explicit: list[Path] = []

    def add(path: Path, explicit: bool) -> None:
        if not path.exists():
            if explicit:
                missing_explicit.append(path)
            return
        resolved = path.resolve()
        if resolved.is_dir():
            dirs.append(resolved)
        elif resolved.is_file():
            files.append(resolved)

    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", "~/.omp/agent")).expanduser()
    for relative in (
        "sessions",
        "logs",
        "blobs",
        "custom-session-files",
        "terminal-sessions",
    ):
        add(agent_dir / relative, False)
    add(agent_dir.parent / "logs", False)
    for filename in (
        "transcripts.db",
        "transcripts.db-shm",
        "transcripts.db-wal",
        "history.db",
        "history.db-shm",
        "history.db-wal",
    ):
        add(agent_dir / filename, False)

    for item in extra_hide:
        add(Path(item).expanduser(), True)

    # Never expose this attempt's host trace path; it is remounted at /tmp/rr-trace.
    add(trace_dir, False)

    # Keep a hidden ancestor from being followed by a redundant child mount.
    all_dirs = sorted(set(dirs), key=lambda p: len(p.parts))
    kept_dirs: list[Path] = []
    for item in all_dirs:
        if any(_is_within(item, ancestor) for ancestor in kept_dirs if item != ancestor):
            continue
        kept_dirs.append(item)

    kept_files: list[Path] = []
    for item in sorted(set(files), key=lambda p: len(p.parts)):
        if item in kept_dirs:
            continue
        if any(_is_within(item, ancestor) for ancestor in kept_dirs):
            continue
        if item in kept_files:
            continue
        kept_files.append(item)

    return kept_dirs, kept_files, missing_explicit


def _nested_mount_dirs(
    ro_mounts: list[Path],
    rw_mounts: list[Path],
    hide_dirs: list[Path],
) -> list[Path]:
    dirs: list[Path] = []
    seen: set[Path] = set()
    for path in [*ro_mounts, *rw_mounts]:
        hidden_ancestors = [hidden for hidden in hide_dirs if _is_within(path, hidden)]
        if not hidden_ancestors:
            continue
        hidden = max(hidden_ancestors, key=lambda item: len(item.parts))
        target = path if path.is_dir() else path.parent
        if target == hidden:
            continue
        current = hidden
        for part in target.relative_to(hidden).parts:
            current = current / part
            if current not in seen:
                seen.add(current)
                dirs.append(current)
    return dirs


def _build_bwrap(
    bwrap: str,
    trace_dir: Path,
    workspace: Path,
    hide_dirs: list[Path],
    hide_files: list[Path],
    ro_mounts: list[Path],
    rw_mounts: list[Path],
) -> list[str]:
    args = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--dev-bind",
        "/dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    for path in hide_dirs:
        args.extend(["--tmpfs", str(path)])
    for path in hide_files:
        args.extend(["--ro-bind", "/dev/null", str(path)])
    for directory in _nested_mount_dirs(ro_mounts, rw_mounts, hide_dirs):
        args.extend(["--dir", str(directory)])
    for path in ro_mounts:
        args.extend(["--ro-bind", str(path), str(path)])
    for path in rw_mounts:
        args.extend(["--bind", str(path), str(path)])
    args.extend(
        [
            "--dir",
            "/tmp/rr-trace",
            "--bind",
            str(trace_dir),
            "/tmp/rr-trace",
            "--dir",
            "/tmp/rr-workspace",
            "--ro-bind",
            str(workspace),
            "/tmp/rr-workspace",
            "--chdir",
            "/tmp/rr-workspace",
        ]
    )
    return args


def _build_omp(
    omp: str,
    model: str,
    thinking: str | None,
    trace_path: str,
    workspace_path: str,
    tools: str,
    extra_args: list[str],
    prompt_path: str,
) -> list[str]:
    args = [omp, "-p", "--model", model]
    if thinking:
        args.append(f"--thinking={thinking}")
    args.extend(
        [
            "--config",
            f"{trace_path}/fallback-failclosed.yml",
            "--cwd",
            workspace_path,
            "--session-dir",
            f"{trace_path}/sessions",
            "--no-tools",
            f"--tools={tools}",
            "--no-extensions",
            "--no-skills",
            "--no-rules",
            "--no-context-files",
            "--no-lsp",
            "--offline",
            "--no-title",
        ]
    )
    args.extend(extra_args)
    args.append(f"@{prompt_path}")
    return args


def _prepare_paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    workspace = _resolve(args.workspace, "workspace")
    trace_dir = _resolve(args.trace_dir, "trace dir")
    if not workspace.exists() or not workspace.is_dir():
        raise ValueError(f"workspace must be an existing directory: {workspace}")
    if _is_within(trace_dir, workspace) or _is_within(workspace, trace_dir):
        raise ValueError("trace dir and workspace must not overlap; use separate directories")

    prompt_path = Path(args.prompt_file).expanduser()
    if args.prompt_file == "-":
        prompt_path = Path("-")
    else:
        prompt_path = _resolve(args.prompt_file, "prompt file")
        if not prompt_path.is_file():
            raise ValueError(f"prompt file does not exist: {prompt_path}")

    if not args.dry_run:
        if trace_dir.exists() and any(trace_dir.iterdir()):
            raise ValueError(
                f"trace dir is not empty: {trace_dir}; use a fresh per-attempt trace dir"
            )
        trace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (trace_dir / "sessions").mkdir(exist_ok=True, mode=0o700)
        prompt_text = sys.stdin.read() if args.prompt_file == "-" else prompt_path.read_text(encoding="utf-8")
        (trace_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
        _write_overlay(trace_dir / "fallback-failclosed.yml", args.model)
    return workspace, trace_dir, prompt_path


def _parse_tools(value: str) -> str:
    tools = ",".join(part.strip() for part in value.split(",") if part.strip())
    if not tools:
        raise ValueError("--tools must name at least one tool")
    requested = {part.split(":", 1)[0] for part in tools.split(",")}
    risky = sorted(requested & RISKY_TOOLS)
    if risky:
        _print_err(
            "warning: --tools includes non-default tool(s) "
            + ", ".join(risky)
            + "; session-log isolation is weaker"
        )
    return tools


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Optional refusal-router isolated attempt launcher."
    )
    parser.add_argument("--model", required=True, help="exact OMP model selector")
    parser.add_argument("--thinking", default=None, help="thinking level, e.g. xhigh")
    parser.add_argument(
        "--prompt-file",
        required=True,
        help="path to the attempt prompt file, or '-' to read stdin",
    )
    parser.add_argument("--workspace", required=True, help="sanitized static-material root")
    parser.add_argument(
        "--trace-dir",
        required=True,
        help="fresh parent-owned per-attempt trace directory",
    )
    parser.add_argument(
        "--tools",
        default="read",
        help="comma-separated OMP tools (default: read)",
    )
    parser.add_argument(
        "--sandbox",
        choices=("auto", "bwrap", "none"),
        default="auto",
        help="OS sandbox mode (default: auto; falls back when bwrap is unavailable)",
    )
    parser.add_argument("--omp", default="omp", help="OMP executable name/path (default: omp)")
    parser.add_argument(
        "--omp-arg",
        action="append",
        default=[],
        help="extra argument passed to omp before the prompt (repeatable)",
    )
    parser.add_argument(
        "--hide",
        action="append",
        default=[],
        nargs="+",
        metavar="PATH",
        help="additional host path(s) to hide inside the bwrap sandbox (repeatable)",
    )
    parser.add_argument(
        "--ro",
        action="append",
        default=[],
        nargs="+",
        metavar="PATH",
        help="host path(s) to expose read-only at the same path inside bwrap (repeatable)",
    )
    parser.add_argument(
        "--rw",
        action="append",
        default=[],
        nargs="+",
        metavar="PATH",
        help="host path(s) to expose read-write at the same path inside bwrap; use per-attempt scratch (repeatable)",
    )
    parser.add_argument("--timeout", type=float, default=None, help="optional timeout seconds")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the launch command without creating files or running OMP",
    )
    args = parser.parse_args()

    try:
        tools = _parse_tools(args.tools)
        workspace, trace_dir, _ = _prepare_paths(args)
    except (ValueError, OSError) as exc:
        return _die(str(exc))

    omp = _find_omp(args.omp)
    if not omp:
        return _die(
            f"OMP CLI not found: {args.omp}. The manual skill flow still works with "
            "in-process task subagents or a self-run omp -p; helper scripts are optional.",
            127,
        )

    use_bwrap = False
    bwrap = shutil.which("bwrap")
    if args.sandbox == "bwrap":
        if not bwrap:
            return _die("bubblewrap not found (bwrap); use --sandbox auto or --sandbox none")
        if not _bwrap_works(bwrap):
            return _die("bubblewrap cannot start in this environment; use --sandbox auto or --sandbox none")
        use_bwrap = True
    elif args.sandbox == "auto":
        if bwrap and _bwrap_works(bwrap):
            use_bwrap = True
        else:
            _print_err(
                "warning: bubblewrap unavailable/not working; running direct omp -p. "
                "Sanitized cwd and minimal tools still apply, but host session logs are "
                "reachable if the model reads absolute paths."
            )
    else:
        _print_err(
            "warning: OS sandbox disabled (--sandbox none); session-log isolation relies "
            "on tool restrictions and trust."
        )

    if args.timeout is not None and args.timeout <= 0:
        return _die("--timeout must be positive")

    if use_bwrap:
        extra_hide = [path for group in args.hide for path in group]
        hide_dirs, hide_files, missing = _hidden_paths(trace_dir, extra_hide, workspace)
        for path in missing:
            _print_err(f"warning: --hide path does not exist, skipping: {path}")
        ro_mounts: list[Path] = []
        rw_mounts: list[Path] = []
        for group, target, label in (
            (args.ro, ro_mounts, "--ro"),
            (args.rw, rw_mounts, "--rw"),
        ):
            for raw_path in (item for group_item in group for item in group_item):
                mount_path = Path(raw_path).expanduser()
                if not mount_path.exists():
                    return _die(f"{label} path does not exist: {mount_path}")
                resolved = mount_path.resolve()
                if _is_within(resolved, Path("/tmp")):
                    return _die(
                        f"{label} path is under /tmp, which bwrap replaces with a private tmpfs: "
                        f"{resolved}; use a path outside /tmp or --sandbox none"
                    )
                target.append(resolved)
        trace_path = "/tmp/rr-trace"
        workspace_path = "/tmp/rr-workspace"
        omp_args = _build_omp(
            omp,
            args.model,
            args.thinking,
            trace_path,
            workspace_path,
            tools,
            args.omp_arg,
            f"{trace_path}/prompt.md",
        )
        cmd = _build_bwrap(
            bwrap, trace_dir, workspace, hide_dirs, hide_files, ro_mounts, rw_mounts
        ) + omp_args
    else:
        if any(args.ro) or any(args.rw):
            _print_err("warning: --ro/--rw are ignored without bwrap; direct mode sees host paths")
        trace_path = str(trace_dir)
        workspace_path = str(workspace)
        cmd = _build_omp(
            omp,
            args.model,
            args.thinking,
            trace_path,
            workspace_path,
            tools,
            args.omp_arg,
            f"{trace_path}/prompt.md",
        )

    if args.dry_run:
        print(shlex.join(cmd))
        return 0

    _print_err(
        f"starting attempt: sandbox={'bwrap' if use_bwrap else 'none'} model={args.model} "
        f"trace={trace_dir} workspace={workspace}"
    )
    env = _sanitized_env()
    try:
        completed = subprocess.run(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _print_err(f"attempt timed out after {args.timeout:g}s; trace={trace_dir}")
        return 124
    except OSError as exc:
        return _die(f"failed to launch attempt: {exc}", 127)

    _print_err(
        f"attempt exited rc={completed.returncode}; trace={trace_dir}; "
        f"sessions={trace_dir / 'sessions'}"
    )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
