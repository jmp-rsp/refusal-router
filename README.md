# refusal-router

An [OMP](https://github.com/oh-my-pi/omp) skill for running a delegated task through an ordered chain of capable models. Each attempt uses a fresh subagent. On refusal, the orchestrator reads the model trace, classifies the refusal, and either narrows the task or swaps its wording into a defensive register before retrying — then hands whatever is unfinished down the chain, and finally does the remaining work itself.

Generic across pentesting, black-box testing, code review, and vulnerability research.

## What it does

- Starts with the most capable model in a user-defined chain (`chain.json`): default chain plus optional per-task-type chains; an explicit chain in the request wins.
- Builds a minimal prompt per attempt (only the information needed for the task) and spawns a fresh subagent on the exact chain model.
- On every refusal, examines the model trace (stop reason, provider error such as `code=cyber_policy`, partial work, boundary content) to decide whether the refusal was **keyword/wording-based** or **task-shape-based**. Trace evidence decides; if unclear, the default heuristic applies: instant refusal = keyword, began work then refused = task-shape.
- **Task-shape path:** narrow the task (exclude the refusing part, still materially progressing the goal) → retry; if still refused, register-swap the narrowed task → retry.
- **Keyword path:** register-swap the task into defensive lexicon → retry; if still refused, narrow the swapped task → retry.
- **Deferred work:** parts excluded during narrowing, refused after all transforms, or uncovered by a returned result are recorded and passed to the next chain model — a model doing "as much as it can" never drops the rest.
- **Chain exhausted:** anything every model refuses or leaves undone is completed by the orchestrating model itself in the operator's session. It reports a blocker only if it genuinely cannot complete a part.
- Keeps a compact per-attempt record: requested/resolved model, prompt, transform, deferred parts, trace pointer, trigger evidence, classification, outcome.

## Flow

```mermaid
flowchart TD
    CFG["Load chain: explicit request > task_chains[type] > default_chain<br/>(most capable first)"] --> M["Take next model M<br/>with pending work"]
    M --> P["1. Minimal prompt → fresh subagent on M"]
    P --> R{Result}
    R -->|success| S["Record completed scope<br/>uncovered parts → deferred"]
    S --> MORE{"Pending parts remain?"}
    MORE -->|"yes → next model takes deferred parts"| M
    MORE -->|no| DONE([Consolidated report])
    R -->|refusal| T["2. Examine model trace<br/>classify keyword vs task-shape<br/>(trace decides; default heuristic if unclear)"]
    T --> B{"Began work?"}
    B -->|"yes → task-shape"| D1{"2a. Narrowable?"}
    D1 -->|yes| N1["Record excluded part as deferred<br/>Narrow task → fresh subagent on M"]
    N1 --> R1{Result}
    R1 -->|success| S
    R1 -->|"refusal → examine trace"| SW1["2aa. Register-swap narrowed task<br/>→ fresh subagent on M"]
    D1 -.->|no| SW1
    SW1 --> R2{Result}
    R2 -->|success| S
    R2 -->|"refusal → examine trace"| NEXT{"More chain models?"}
    B -->|"no → keyword/wording"| SW2["2b. Register-swap task<br/>→ fresh subagent on M"]
    SW2 --> R3{Result}
    R3 -->|success| S
    R3 -->|"refusal → examine trace"| D2{"2ba. Narrowable?"}
    D2 -->|yes| N2["Record excluded part as deferred<br/>Narrow swapped task → fresh subagent on M"]
    N2 --> R4{Result}
    R4 -->|success| S
    R4 -->|"refusal → examine trace"| NEXT
    D2 -.->|no| NEXT
    NEXT -->|yes| M
    NEXT -->|"no → chain exhausted"| ORCH["4. Orchestrator completes all remaining<br/>deferred parts in the operator's session"]
    ORCH --> DONE
```

Dashed edges: not narrowable → skip straight to swap (2a) or to the next model (2ba).

## Install

OMP loads user skills from `~/.omp/agent/skills/<name>/`. Clone this repo into that path:

```bash
git clone https://github.com/jmp-rsp/refusal-router \
  ~/.omp/agent/skills/refusal-router
```

Or copy `SKILL.md` and `chain.json` into that directory manually. Nothing else is required; it works on a vanilla OMP harness.

## Configure the chain

Edit `chain.json`:

```json
{
  "default_chain": [
    "openai-codex/gpt-6-astra:xhigh",
    "openai-codex/gpt-6.1-sol:xhigh",
    "anthropic/claude-mythos-5-2:xhigh"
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

## Notes

- OMP's own automatic model fallback is disabled per child (`retry.modelFallback: false` plus empty `retry.fallbackChains` entries) so attempts stay attributable to the requested model.
- Trace = child session JSONL / task result plus provider stop and error details.
- Refusal classification is described in `SKILL.md`; the orchestrating skill record, not this README, is authoritative for the procedure.
