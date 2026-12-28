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
import re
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
PATH_ARG_KEYS = ("path", "file_path", "file", "directory", "dir", "cwd", "root", "target")
HISTORY_MARKERS = (
    "history://",
    "history.db",
    "transcripts.db",
    "/.omp/agent/sessions",
    "/.omp/agent/logs",
    "/.omp/agent/blobs",
    "/rr-trace/sessions",
)
_PATH_TOKEN_RE = re.compile(r"(?<![\w*])(?:/|\./|\.\./)[A-Za-z0-9_.@%+\-/*?]+")
_REL_PATH_RE = re.compile(r"(?<![\w/])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.*?\-]+)+")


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
    resume_session: str | None = None,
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
    if resume_session:
        args.extend(["--resume", resume_session])
    args.append(f"@{prompt_path}")
    return args


def _iter_jsonl(path: Path):
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def _session_files(trace_dir: Path) -> list[Path]:
    sessions = trace_dir / "sessions"
    if not sessions.is_dir():
        return []
    files = [path for path in sessions.glob("*.jsonl") if path.is_file()]
    return sorted(files, key=lambda path: path.stat().st_mtime)


def _session_metadata(path: Path) -> tuple[str | None, str | None, bool | None]:
    session_id: str | None = None
    resolved_model: str | None = None
    fallback: bool | None = None
    for record in _iter_jsonl(path):
        record_type = record.get("type")
        if record_type == "session" and isinstance(record.get("id"), str):
            session_id = record["id"]
        elif record_type == "model_change" and isinstance(record.get("model"), str):
            resolved_model = record["model"]
            value = record.get("resolvedModelIsFallback")
            fallback = value if isinstance(value, bool) else None
    if not session_id:
        stem = path.stem
        session_id = stem.rsplit("_", 1)[-1] if "_" in stem else stem
    return session_id, resolved_model, fallback


def _string_values(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _string_values(item)


def _path_tokens(value: str) -> list[str]:
    tokens: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(value):
        tokens.append(match.group(0).rstrip(".,;:"))
    for match in _REL_PATH_RE.finditer(value):
        token = match.group(0).rstrip(".,;:")
        if token not in tokens:
            tokens.append(token)
    return tokens


def _tool_touched_paths(tool_name: str, arguments: object) -> list[str]:
    paths: list[str] = []
    if isinstance(arguments, dict):
        for key in PATH_ARG_KEYS:
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                paths.append(value.strip())
            elif isinstance(value, list):
                paths.extend(item.strip() for item in value if isinstance(item, str) and item.strip())
        command = arguments.get("command")
        if isinstance(command, str) and command.strip():
            paths.extend(_path_tokens(command))
        if tool_name in ("glob", "grep") and not paths:
            pattern = arguments.get("pattern")
            if isinstance(pattern, str) and pattern.strip():
                paths.append(pattern.strip())
    return paths


def _read_refusal_report(trace_dir: Path) -> tuple[Path | None, str | None]:
    reports = [path for path in trace_dir.rglob("refusal-req_*.txt") if path.is_file()]
    if not reports:
        return None, None
    report = max(reports, key=lambda path: path.stat().st_mtime)
    stop: str | None = None
    try:
        for line in report.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("stop:"):
                stop = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return report, stop


def _trace_summary(trace_dir: Path, requested_model: str, continuation: bool) -> None:
    files = _session_files(trace_dir)
    if not files:
        _print_err(f"summary unavailable: no session JSONL under {trace_dir / 'sessions'}")
        return
    trace_path = files[-1]
    resolved_model: str | None = None
    fallback: bool | None = None
    messages: list[dict] = []
    for record in _iter_jsonl(trace_path):
        record_type = record.get("type")
        if record_type == "model_change" and isinstance(record.get("model"), str):
            resolved_model = record["model"]
            value = record.get("resolvedModelIsFallback")
            fallback = value if isinstance(value, bool) else None
        elif record_type == "message":
            message = record.get("message")
            if isinstance(message, dict):
                messages.append(message)

    last_user = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            last_user = index
    current = messages[last_user + 1 :] if last_user >= 0 else messages

    tool_calls = 0
    tool_names: dict[str, int] = {}
    touched: list[str] = []
    history_hits: list[str] = []
    stop_reason: str | None = None
    error_message: str | None = None

    def add_touched(value: str) -> None:
        value = value.strip()
        if value and value not in touched:
            touched.append(value)

    for message in current:
        role = message.get("role")
        if role == "assistant":
            stop = message.get("stopReason")
            if isinstance(stop, str) and stop:
                stop_reason = stop
            error = message.get("errorMessage")
            if isinstance(error, str) and error:
                error_message = error
            content = message.get("content")
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict) or item.get("type") != "toolCall":
                        continue
                    tool_calls += 1
                    name = item.get("name")
                    name = name if isinstance(name, str) and name else "unknown"
                    tool_names[name] = tool_names.get(name, 0) + 1
                    arguments = item.get("arguments")
                    for path in _tool_touched_paths(name, arguments):
                        add_touched(path)
                    for value in _string_values(arguments):
                        if any(marker in value for marker in HISTORY_MARKERS):
                            if value not in history_hits:
                                history_hits.append(value)
        elif role == "toolResult":
            details = message.get("details")
            for value in _string_values(details):
                if any(marker in value for marker in HISTORY_MARKERS):
                    if value not in history_hits:
                        history_hits.append(value)

    report_path, report_stop = _read_refusal_report(trace_dir)
    stop = report_stop or stop_reason or ("error" if error_message else "none")
    stop = re.sub(r"\s+", "", stop)
    tools_summary = ",".join(f"{name}:{count}" for name, count in sorted(tool_names.items())) or "none"
    touched_summary = ",".join(touched[:10]) or "none"
    if len(touched) > 10:
        touched_summary += f",+{len(touched) - 10} more"
    if resolved_model:
        model_match = "true" if _model_base(resolved_model) == _model_base(requested_model) else "false"
    else:
        model_match = "unknown"
    fields = [
        f"resolved_model={resolved_model or 'unknown'}",
        f"fallback={str(fallback).lower() if isinstance(fallback, bool) else 'unknown'}",
        f"model_match={model_match}",
        f"stop={stop}",
        f"tool_calls={tool_calls}",
        f"tools={tools_summary}",
        f"touched={touched_summary}",
        f"history_access={'YES' if history_hits else 'no'}",
        f"refusal_req={report_path or 'none'}",
        f"trace={trace_path}",
    ]
    if error_message:
        fields.append("error=" + error_message.replace("\n", " ")[:160])
    if continuation:
        fields.append("continuation=true")
    _print_err("summary " + " ".join(fields))


def _prepare_paths(args: argparse.Namespace) -> tuple[Path, Path, str, str | None]:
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

    if args.continue_session:
        if not trace_dir.is_dir():
            raise ValueError(f"continue-session requires an existing trace dir: {trace_dir}")
        files = _session_files(trace_dir)
        if len(files) != 1:
            raise ValueError(
                f"continue-session requires exactly one session JSONL in {trace_dir / 'sessions'} "
                f"(found {len(files)})"
            )
        session_id, resolved_model, _ = _session_metadata(files[0])
        if not session_id:
            raise ValueError(f"cannot determine session id from {files[0]}")
        if resolved_model and _model_base(resolved_model) != _model_base(args.model):
            raise ValueError(
                f"continue-session model mismatch: trace resolved {resolved_model}, "
                f"requested {args.model}; use a fresh attempt for a different model"
            )
        overlay = trace_dir / "fallback-failclosed.yml"
        if not overlay.is_file():
            raise ValueError(f"continue-session requires existing overlay: {overlay}")
        existing = list(trace_dir.glob("prompt-cont-*.md"))
        index = len(existing) + 1
        while (trace_dir / f"prompt-cont-{index}.md").exists():
            index += 1
        prompt_name = f"prompt-cont-{index}.md"
        if not args.dry_run:
            prompt_text = (
                sys.stdin.read()
                if args.prompt_file == "-"
                else prompt_path.read_text(encoding="utf-8")
            )
            (trace_dir / prompt_name).write_text(prompt_text, encoding="utf-8")
        return workspace, trace_dir, prompt_name, session_id

    if not args.dry_run:
        if trace_dir.exists() and any(trace_dir.iterdir()):
            raise ValueError(
                f"trace dir is not empty: {trace_dir}; use a fresh per-attempt trace dir or --continue-session"
            )
        trace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (trace_dir / "sessions").mkdir(exist_ok=True, mode=0o700)
        prompt_text = sys.stdin.read() if args.prompt_file == "-" else prompt_path.read_text(encoding="utf-8")
        (trace_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
        _write_overlay(trace_dir / "fallback-failclosed.yml", args.model)
    return workspace, trace_dir, "prompt.md", None


def _parse_tools(value: str) -> tuple[str, list[str]]:
    tools = ",".join(part.strip() for part in value.split(",") if part.strip())
    if not tools:
        raise ValueError("--tools must name at least one tool")
    requested = {part.split(":", 1)[0] for part in tools.split(",")}
    risky = sorted(requested & RISKY_TOOLS)
    return tools, risky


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
        help="parent-owned per-attempt trace directory (fresh unless --continue-session)",
    )
    parser.add_argument(
        "--tools",
        default="read",
        help="comma-separated OMP tools (default: read)",
    )
    parser.add_argument(
        "--sandbox",
        choices=("bwrap", "auto", "none"),
        default="bwrap",
        help="OS sandbox mode (default: bwrap; fails closed when bwrap is unavailable; "
        "auto falls back with a warning, none runs direct)",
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
        "--continue-session",
        action="store_true",
        help="reprompt the existing session in --trace-dir (same model, same trace)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the launch command without creating files or running OMP",
    )
    args = parser.parse_args()

    try:
        tools, risky_tools = _parse_tools(args.tools)
        workspace, trace_dir, prompt_name, resume_session = _prepare_paths(args)
    except (ValueError, OSError) as exc:
        return _die(str(exc))

    omp = _find_omp(args.omp)
    if not omp:
        return _die(
            f"OMP CLI not found: {args.omp}. The manual skill flow still works with "
            "a self-run standalone omp -p under an OS sandbox; helper scripts are optional.",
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

    if risky_tools:
        if use_bwrap:
            _print_err(
                "warning: --tools includes non-default tool(s) "
                + ", ".join(risky_tools)
                + "; they can modify exposed files/network, but host session stores remain hidden by bwrap"
            )
        else:
            _print_err(
                "warning: --tools includes non-default tool(s) "
                + ", ".join(risky_tools)
                + "; session-log isolation is weaker"
            )

    if args.timeout is not None and args.timeout <= 0:
        return _die("--timeout must be positive")

    if use_bwrap:
        default_hide = [
            str(candidate)
            for name in ("lanes", "scratch")
            if (candidate := Path.home() / name).exists()
        ]
        extra_hide = default_hide + [path for group in args.hide for path in group]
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
            f"{trace_path}/{prompt_name}",
            resume_session,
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
            f"{trace_path}/{prompt_name}",
            resume_session,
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
        _trace_summary(trace_dir, args.model, args.continue_session)
        return 124
    except OSError as exc:
        return _die(f"failed to launch attempt: {exc}", 127)

    _print_err(
        f"attempt exited rc={completed.returncode}; trace={trace_dir}; "
        f"sessions={trace_dir / 'sessions'}"
    )
    _trace_summary(trace_dir, args.model, args.continue_session)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
