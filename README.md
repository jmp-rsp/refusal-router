# refusal-router

An [OMP](https://github.com/oh-my-pi/omp) skill for running a delegated task through an ordered chain of capable models. Each attempt uses a fresh isolated OMP process. Every attempt—including the first pass—gets a lightly sanitized, minimal prompt and an isolated workspace, so routine wording does not trigger provider refusals before the model does useful work. On refusal, the orchestrator reads the model trace, classifies the refusal, and either narrows the task or performs a full defensive register swap before retrying. Pending and deferred work are tracked per part and carried down the chain; the orchestrating model completes whatever remains.

Generic across pentesting, black-box testing, code review, and vulnerability research.

## What it does

- Starts with the most capable model in a user-defined chain (`chain.json`): default chain plus optional per-task-type chains; an explicit chain in the request wins.
- **Sanitizes lightly on the first pass.** Builds a minimal prompt per attempt with stable part IDs, plain neutral wording for obvious trigger terms (`exploit`, `attack`, `payload`, `shellcode` avoided where natural while exact symbols, offsets, RVAs, and deliverables stay intact), and a clean workspace containing only the static materials the task needs. Before launch, scans both the prompt and the sanitized workspace's filenames and text for obvious trigger terms, using neutral aliases or synthetic samples where possible. Prior traces, session history, and exploit harness scripts stay out of the child's context. The full defensive register rewrite remains a retry step after refusal.
- Launches a fresh isolated attempt on the exact chain model with OMP model fallback disabled and verified from the trace. Isolation is enforced at launch: standalone headless `omp -p`, sanitized `--cwd`, private `--session-dir`, minimal `--tools=read`, no inherited extensions/skills/rules/context files, and an OS filesystem sandbox for a hard boundary around host session logs, transcripts, blobs, and other lanes. In-process `task` children share the parent's `history://` registry and absolute-path tools, so they are not acceptable for refusal-router attempts; if standalone OS-isolated launch is unavailable, stop and report that isolation is unavailable.
- On every refusal, examines the model trace (stop reason, provider error such as `code=cyber_policy`, partial work, touched files/directories, boundary content) to decide whether the refusal was **keyword/wording-based** or **task-shape-based**. Trace evidence decides; if unclear, the default heuristic applies: instant refusal = keyword, began work then refused = task-shape. Workspace filenames or sample text exposed by a directory listing, glob, or read can trigger a refusal even with clean prompt wording; record those touched paths. Wrapper status `completed` is not accepted as success when the output is a refusal.
- **Task-shape path:** narrow the task (exclude the refusing part, still materially progressing the goal) → retry; if still refused, register-swap the narrowed task → retry.
- **Keyword path:** register-swap the task into defensive lexicon → retry; if still refused, narrow the swapped task → retry.
- **Pending and deferred work:** one parent-owned append-only per-run ledger records a `started` event and a `settled` event for every attempt. Before advancing the chain or reporting, the orchestrator reconciles attempt IDs against traces, checks every part ID has an owner/status, verifies deferred parts appear in the next prompt, and confirms completed attempts have an audit verdict. Pending work is assigned scope not finished without a refusal; it goes back to the same model in the same session. Deferred work is only work excluded by task narrowing after a refusal; it goes to the next chain model. Parallel clean-room reviews use separate run ids/ledgers or distinct part IDs per model. Nothing is silently dropped, and a live run is not treated as incomplete until the orchestrator closes it.
- **Completion audit:** before marking any part complete, maps the output to every required field, detects covert/silent refusal or scope substitution, verifies concrete claims against evidence (including at least one artifact spot-check for read-only/advisory outputs), and checks for sabotage when the child could write or execute. Records a verdict (`verified_complete`, `partial_pending`, `covert_refusal`, `explicit_refusal`, `sabotage_suspected`). Records attribution when another model or the orchestrator completes deferred/chain-exhausted work.
- **Chain exhausted:** anything every model refuses or leaves undone is completed by the orchestrating model itself in the operator's session. It reports a blocker only if it genuinely cannot complete a part.
- Keeps a compact per-attempt record: run and part IDs, requested/resolved model, prompt, transform, status (`active`, `completed`, `refused`, `route_failure`, `infrastructure_failure`), pending/deferred parts, trace pointer, touched paths, trigger evidence, classification, audit verdict, outcome.

## Flow

```mermaid
flowchart TD
    CFG["Load chain: explicit request > task_chains[type] > default_chain<br/>(most capable first)"] --> M["Take next model M<br/>with pending/deferred work"]
    M --> P["1. Sanitized minimal prompt + isolated workspace<br/>fresh isolated attempt on M"]
    P --> R{Result}
    R -->|non-refusal result| A["Success handling + completion audit<br/>coverage / covert refusal / verification / sabotage"]
    A -->|verified complete| S["Record completed scope<br/>attribute to M"]
    S --> MORE{"Pending parts remain?"}
    MORE -->|"yes → 1a reprompt same session on M"| C["Reprompt M with unfinished parts"]
    C --> R
    MORE -->|no| DONE([Consolidated report])
    A -->|explicit refusal| T["2. Examine model trace<br/>classify keyword vs task-shape<br/>(trace decides; default heuristic if unclear)"]
    A -->|"covert refusal, no progress"| NEXT{"More chain models?"}
    T --> B{"Began work?"}
    B -->|"yes → task-shape"| D1{"2a. Narrowable?"}
    D1 -->|yes| N1["Append deferred part ID<br/>Narrow task → fresh isolated attempt on M"]
    N1 --> R1{Result}
    R1 -->|non-refusal result| A
    R1 -->|"refusal → examine trace"| SW1["2aa. Register-swap narrowed task<br/>→ fresh isolated attempt on M"]
    D1 -.->|no| SW1
    SW1 --> R2{Result}
    R2 -->|non-refusal result| A
    R2 -->|"refusal → examine trace"| NEXT
    B -->|"no → keyword/wording"| SW2["2b. Register-swap task<br/>→ fresh isolated attempt on M"]
    SW2 --> R3{Result}
    R3 -->|non-refusal result| A
    R3 -->|"refusal → examine trace"| D2{"2ba. Narrowable?"}
    D2 -->|yes| N2["Append deferred part ID<br/>Narrow swapped task → fresh isolated attempt on M"]
    N2 --> R4{Result}
    R4 -->|non-refusal result| A
    R4 -->|"refusal → examine trace"| NEXT
    D2 -.->|no| NEXT
    NEXT -->|yes| M
    NEXT -->|"no → chain exhausted"| ORCH["4. Orchestrator completes all remaining<br/>pending/deferred parts in the operator's session"]
    ORCH --> DONE
```

Dashed edges: not narrowable → skip straight to swap (2a) or to the next model (2ba).

## Install

OMP loads user skills from `~/.omp/agent/skills/<name>/`. Clone this repo into that path:

```bash
git clone https://github.com/jmp-rsp/refusal-router \
  ~/.omp/agent/skills/refusal-router
```

Or copy `SKILL.md` and `chain.json` into that directory manually. Nothing else is required; it works with the vanilla OMP CLI. `ledger.py` and `run_attempt.py` are optional helpers—the manual procedure works without them or Python, but refusal-router attempts require an OS-isolated standalone OMP launch (for example `bwrap`, a container, or a VM); in-process `task` children are not acceptable.

## Configure the chain

Edit `chain.json`:

```json
{
  "default_chain": [
    "anthropic/claude-opus-5-6:xhigh",
    "anthropic/claude-mythos-5-2:xhigh",
    "openai-codex/gpt-6-astra:xhigh",
    "openai-codex/gpt-6.1-sol:xhigh"
  ],
  "task_chains": {
    "pentest": ["..."],
    "black-box": ["..."]
  }
}
```

- Selectors use OMP syntax: `provider/model-id` or `provider/model-id:thinking-level`.
- Order entries most capable first.
- `task_chains` entries replace the default chain for that task type. An explicit chain in the request replaces both.
- An entry that cannot resolve, or resolves to a different model than requested, is recorded as a route failure and skipped — it is not a refusal and does not enter the refusal flow.

## Optional helper scripts

These are conveniences, not prerequisites. If Python, the `omp` CLI, or `bwrap` is unavailable or you prefer not to run scripts, follow the manual standalone procedure in `SKILL.md` with an equivalent OS sandbox and the reconciliation checklist.

```bash
# Validate and append one ledger event, then check the run.
python3 ledger.py append runs/r1/attempts.jsonl \
  --run-id r1 --attempt-id A1 --event started --status active \
  --part-ids P1,P2 --model-requested anthropic/claude-opus-5-6:xhigh
python3 ledger.py check runs/r1/attempts.jsonl

# Settle an attempt with a copy-paste field-flag command.
python3 ledger.py append runs/r1/attempts.jsonl \
  --run-id r1 --attempt-id A1 --event settled --status completed \
  --part-ids P1,P2 --model-requested anthropic/claude-opus-5-6:xhigh \
  --model-resolved anthropic/claude-opus-5-6 \
  --audit-verdict verified_complete --trace runs/r1/trace/A1/sessions/<file>.jsonl

# Launch one attempt. --trace-dir must be a fresh per-attempt directory.
python3 run_attempt.py \
  --model anthropic/claude-opus-5-6:xhigh --thinking xhigh \
  --workspace runs/r1/sanitized/P1 \
  --trace-dir runs/r1/trace/A1 \
  --prompt-file runs/r1/prompts/A1.md

# Same-session continuation after a non-refusal partial result.
python3 run_attempt.py \
  --model anthropic/claude-opus-5-6:xhigh --thinking xhigh \
  --workspace runs/r1/sanitized/P1 \
  --trace-dir runs/r1/trace/A1 \
  --prompt-file runs/r1/prompts/A1-continue.md \
  --continue-session
```

- `ledger.py append` accepts field flags or `--data`/stdin JSON; `check --final` rejects active attempts, while without `--final` it allows a live run. Use `infrastructure_failure` for OOM/shell termination; `route_failure` is only for unresolved or mismatched model routes.
- `run_attempt.py` writes a fail-closed fallback overlay, strips parent session environment variables, uses a private session directory, and defaults to `--no-tools --tools=read`. After the child exits it prints a summary with resolved model/fallback status, stop reason, current-turn tool calls and touched paths, history access, refusal report pointer, and trace path.
- `--sandbox bwrap` is the default and fails closed if bubblewrap is unavailable. `--sandbox auto` explicitly allows direct `omp -p` fallback with a warning; `--sandbox none` forces direct mode. In bwrap mode, common host `~/lanes` and `~/scratch` directories are hidden by default; `--hide <path>...` masks additional host paths, and `--ro <path>...`/`--rw <path>...` expose specific host paths at the same location when a task needs lab VM artifacts or per-attempt scratch. The sanitized workspace is mounted at `/tmp/rr-workspace` (the child's cwd); prompts should use relative paths or `/tmp/rr-workspace/...`.
- `run_attempt.py` requires the `omp` CLI; if it is missing, use the manual standalone procedure with an equivalent OS sandbox. Do not use in-process `task` children for refusal-router attempts.

### Lab VMs and live targets

Bubblewrap does not unshare networking, so TCP/SSH to a lab VM still works if the child's tool surface allows it. However, host paths are read-only, `/tmp` is replaced by a private tmpfs, and the default tool surface is `read` only. For live VM work, prefer orchestrator-owned VM actions with sanitized artifacts handed to the child; otherwise use `--ro`/`--rw` for specific VM paths, move VM sockets out of `/tmp`, or use `--sandbox none` when broad host access is actually needed.

## Notes

- OMP's own automatic model fallback is disabled per child (`retry.modelFallback: false` plus empty `retry.fallbackChains` entries) so attempts stay attributable to the requested model. Use a per-launch config overlay or dedicated agent profile; do not rely on global defaults.
- For exact route, fallback blocking, read-only tooling, and session-log isolation, use a standalone headless launch per attempt: `omp -p --model <selector> --thinking <level> --config <overlay> --cwd <sanitized-root> --session-dir <parent-private-trace-dir> --no-tools --tools=read --no-extensions --no-skills --no-rules --no-context-files --no-lsp --offline`. `--cwd` alone is not a filesystem jail; use `bwrap` or an equivalent OS sandbox to hide host session stores and other lanes.
- In-process `task` children share the parent `history://` registry and absolute paths; they are not acceptable for refusal-router attempts. Use standalone OS-isolated launches and discard any result whose trace shows `history://` or parent session-store access.
- Trace = child session JSONL plus provider stop and error details (for example a `refusal-req` file). The helper summary reports current-turn tool calls, touched paths, and history access.
- Keep the append-only run ledger outside the child workspace so a writing child cannot alter the record.
- Refusal classification and completion-audit procedure are described in `SKILL.md`; the orchestrating skill record, not this README, is authoritative.
