# Shared-model swarm

Work lives on `feature/persistent-memory-swarm`, based on upstream develop
`9cfa9e8`. `origin` is the personal fork; never push directly to upstream develop.
No generated runtime, weights, logs or case databases belong in Git.

## Current validation status

The deterministic suite contains 206 passing tests (baseline and swarm). Real model
calls are separate, nondeterministic experiments and are not required by the tests.
The operator reports successful Windows live construction and dagger production,
followed by a command for three daggers toward enemy core (139,40) alongside a
three-dagger training order. Latest-state checks passed and both actions returned
ok=true. That newer live report is separate from the older frozen replay and forced
candidate diagnostic below; their results have not been relabeled as autonomous wins.
A full DeepSeek PvP outcome and controlled role/memory ablations remain unverified.
Persistent cases are opt-in and not enabled by either default launcher.

## Implemented paths

The baseline remains `python -m mindustry_agent`. The swarm uses the same
`policy.compact_state`, action validator/preflight, `OpenAICompatibleLlm` and
`MindustryClient`/Java action API. Shared transport uses `complete_json`; baseline `decide`/repair behavior is unchanged.
The common compressor accepts an optional production-anchor limit; its baseline
default stays 24 while swarm retains all server anchors.
Initial swarm gameplay scope is `stockpile_rts_pvp`.

- `views.py`: role projections, full friendly/enemy unit tables and all enemy
  structure rows. Baseline compression caps units at 20/40 and enemy buildings at
  180; swarm restores these tactical identities before projecting. Production gets
  economy, costs, factories, upgrades/construction queues, squads and threat summaries;
  combat gets rosters, capabilities, targets, squads, losses, territory and pending
  production. Commander gets summaries, proposals and the board, not raw state.
- `proposals.py`: role/unique ID/observation tick/expiry/goal/evidence/resource and
  unit reservations/actions/preconditions/dependencies/strategic exclusive keys.
  New role outputs use runner-owned expiry at original observation + 7200 ticks;
  the observation is never rebased and older proposals are never renewed. Preconditions support `eq`, `gte`, `lte`, `exists`
  on semantic state paths, e.g. `['core','items','copper']`; use unit IDs, not table
  row offsets, for identity. Dependencies require prior all-action-success receipts;
  they do **not** establish production completion. Observe completed prerequisites.
- `roles.py`: combat requests first, production replies in the same turn, combat
  reconsiders next turn. All roles share one endpoint/model, with separate prompts
  and views. No fixed build order, force composition, map objective sequence or
  scripted phases. Reference IDs are bound to observed coordinates before refresh
  can reassign them. Malformed output fails closed; transport/schema failures count
  in validity metrics. Parsed usage is retained separately from unavailable usage.
- `progress.py`: checks universal no-action against live queues/squads/server-backed
  plans and offered options. With no progress, requests at most one reconsideration
  per eligible role, sharing the two-call contract-repair budget. Combat without
  troops or useful observed core work/threats is skipped during recovery. Continued valid waiting is
  `strategic_stall`; Python never picks a build or force composition. Production sees
  a refreshed state and combat requests before its sequential call.
- `dry_run.py`: frozen replay through roles, bounded recovery, arbitration and the
  single dry-run executor, with optional independent JSON Schema checks. No game API
  is contacted; seeded old empty replies can explicitly exercise recovery.
- `coordinator.py`: merge nonconflicting proposals without commander inference.
  Call commander only for asset/resource/action-budget/strategic conflicts or new
  infeasible/late request replies. A phase label change alone is ignored. Commander can
  select/defer IDs and revise the directive, not invent actions or bypass validation.
  Reservations are compiled from server-exposed action costs, not model inventory declarations. Implicit selectors reserve
  all eligible units conservatively. Separate construction proposals require queue
  priority arbitration. Java owns actual scheduling, costs and placement legality.
- `memory.py`: episode scratchpad with goals/proposals/requests/replies/reservations,
  emergency asset locks, bounded outcomes and commander directive; active plans require live server work before counting
  as progress. Revisions
  supersede a role's prior proposals; messages expire separately. At most 48 current
  proposals and 100 live messages. Submitted IDs prevent replay after HTTP ambiguity.
- `runner.py`: **one writer** refreshes latest facts, checks episode/expiry/conditions/
  dependencies/asset locks and common preflight, then submits once. Per-index server
  receipts map back to proposal IDs. New conflicts defer their participants. Partial
  batch failures cannot be rolled back. Do not run baseline and swarm for one team
  concurrently. Java echoes request_id but does not provide request deduplication.
- `fast_response.py`: opt-in `--fast-response` polls server during model transport,
  default once per second. Only the transport runs in a worker thread; the caller
  owns board mutation and the executor. Observed primary-core health decline with
  the same live core and an active defender on a noncombat task may propose
  `command_core_unit: defend_core`. No first-observation guess or fixed threat radius.
  Latest-state preconditions still apply. A 180-tick core-unit lock prevents a stale
  model response immediately undoing the emergency. Already defending/intercepting
  means no extra order. Other threats and distributed-core defense remain future work.

Latest Java has **two parallel sequential construction slots**; some inherited
prompt/summary descriptions still say one sequential queue. The authoritative
server contract takes precedence. Python does not reproduce the game's scheduler.

## Three distinct memory layers

1. Latest server state is authoritative.
2. Scratchpad is episode-local working context, not learned truth.
3. `cases.py` implements opt-in persistent **observational cases** in SQLite.

Ingestion is offline and requires a real completed swarm run with server terminal
state (or matching previous_episode_result after map rotation). A case joins:
recorded situation → selected actions → complete known positive/negative execution
receipts → later same-episode battlefield observation → terminal outcome and
applicability. It checks `before <= observed <= applied < after <= ended` chronology,
team/episode/environment consistency and required evidence. Source content hashes
and record indices locate the supporting log. Turn-limit, dry, unknown transport,
missing-after or missing-terminal runs cannot qualify. Corrupt JSON is rejected.

These checks validate recorded evidence structure, **not authenticity of a tampered
log or a causal claim that an accepted action was a good strategy**. The before/after
association explicitly names elapsed-time, opponent and concurrent-order confounders.
Store defeats and failed choices as counterexamples. The entire batch is the choice,
so this stage does not attribute a win to an individual role or train reward labels.

`--environment-id` is an operator-reviewed game/plugin build + rules revision ID.
Do not invent one to reuse cases across unreviewed builds. Retrieval requires an
exact environment/schema/map/rules/mode match, the same team perspective, a different
episode and comparable current force/economy totals; it ranks overlapping type/
resource composition without favoring wins automatically. At most three cases,
4000 bytes per prompt summary. Oversized summaries are omitted whole. Raw logs never
enter model context. Runtime DB access is read-only, and DB errors are reported and
fall back to no cases. Offline save is idempotent; a case ID cannot change evidence.

```bash
# Existing game/model API required; dry run still sends model requests.
python -m mindustry_agent.swarm.runner --once --dry-run --team sharded
python -m mindustry_agent.swarm.runner --max-turns 20 --fast-response --team sharded

# After a real completed match, review the environment ID and ingest offline.
python -m mindustry_agent.swarm.cases runs/completed-swarm.jsonl \
  --database agent_memory/cases.sqlite3 --environment-id GAME_PLUGIN_RULES_REVISION
python -m mindustry_agent.swarm.runner --case-db agent_memory/cases.sqlite3 \
  --environment-id GAME_PLUGIN_RULES_REVISION --max-turns 20
```

No automatic online memory writes, SFT, DPO or RL are enabled.

Local launchers enable `--structured-output`: an optional JSON-schema decoder
contract in the shared LLM transport. It constrains role/observation identity,
message recipients, expiry choices (10/30/60 seconds) and additional condition paths
to offered current scalar facts. It does not choose actions, targets, units or build
orders, and does not replace common policy/preflight or Java validation. Extra
conditions may be empty because ordinary resource/asset checks already run.
`action_contract.py` projects the actual shared API syntax; command modes are shared
with policy.py and schema/validator synchronization is tested. `schema.py` specializes
that syntax by observed choices, not a duplicate game legality validator. No placeholder
facility IDs from documentation examples are sent as usable choices. A structurally
valid response can still be tactically poor or fail feasibility. Reports distinguish
schema validity, observed preflight and current-state readiness. For a plain JSON
ablation use the module directly without the flag, or Windows `-PlainJson`.
Providers without JSON-schema support should use plain JSON; no silent fallback.
The baseline single-agent decoder remains unchanged, so record this setting as a
potential experimental confounder. Retrieved case IDs are recorded per role call.


For Windows gameplay with Linux-only model serving, see [WINDOWS.md](WINDOWS.md).
No game service is installed or started on the lab GPU server.

## Replay, evaluation and model setup

```bash
# Offline, works on baseline or swarm logs.
python -m mindustry_agent.swarm.audit runs/existing.jsonl
python -m mindustry_agent.swarm.report runs/existing.jsonl
python -m unittest discover -s tests -q

# MODEL REQUESTS: use only after shared-GPU permission. Never writes game actions.
python -m mindustry_agent.swarm.benchmark runs/existing.jsonl --concurrency 1 --max-snapshots 3
python -m mindustry_agent.swarm.benchmark runs/existing.jsonl --concurrency 2 --max-snapshots 3
```

Audit checks complete unit IDs/health/coordinates, enemy structure targets, role
cost/queue facts, shared core/loss/territory fields, and reports bytes separately
from tokens. This does not prove a projected view contains every strategic cue.
Benchmark reports per-request JSON/role-schema validity, actual provider usage,
latency and aggregate throughput. Failures stay in the denominator. Initial replay
benchmarks use independent role calls with empty boards, not match win rates.

Report reads actual prompt_tokens (baseline may include JSON repair calls), known
no-effect receipts using shared learning helpers, conflicts/rejections, emergency
batches, terminal outcome and first **observed** production/secure control/enemy-core
damage ticks. These are observation bounds, not exact event timestamps. Unknown or
unobserved values remain null. Strategic ineffectiveness and GPU-memory measurement
need separate evidence; API acceptance does not establish useful military progress.

2026-11-25 host diagnostics outside the sandbox found **2 × NVIDIA A100 80GB PCIe**,
driver 570.133.07, both at 0% and about 14MiB used at that moment. Recheck availability
before use. In-sandbox nvidia-smi cannot communicate with the driver. No existing
Ollama executable/default model directory or service at 11434 was found; no game API
was listening on 8765. No JSONL match files exist in this checkout or fetched Git
history; README explicitly excludes generated logs. Historical 45k–52k inputs remain
unverified until original `runs/*.jsonl` files are supplied.

The isolated server helper `scripts/swarm_ollama.py` uses project-local executable,
models and logs, loopback port 11435, one model and an explicitly selected idle GPU.
It disables Vulkan so CUDA_VISIBLE_DEVICES also confines effective device selection.
It never changes systemd services, drivers or other users' jobs. Ollama itself may
create its ordinary account key directory; no credentials are read by this project.
Runtime archive and models stay ignored under `.local/ollama`; logs under `runs`.

```bash
# After extracting the official Linux amd64 archive into .local/ollama:
python scripts/swarm_ollama.py start --gpu 0 --port 11435
python scripts/swarm_ollama.py status --port 11435
# Local client selection (the baseline config defaults are unchanged):
export LLM_BASE_URL=http://127.0.0.1:11435/v1
export LLM_MODEL=qwen3:14b
export LLM_REASONING_EFFORT=none
python scripts/swarm_ollama.py stop  # verifies ownership/command/start time of its recorded PID
```

Default server context is 32768, parallel requests 1 and idle unload 60 seconds.
Measure compression before sending larger live states; this is not a claim that an
old 52k-token baseline fits. Qwen3 14B Q4_K_M is an initial candidate, not the final
model choice. Official installation/model/API references:
[Linux](https://docs.ollama.com/linux), [Qwen3 14B](https://ollama.com/library/qwen3:14b),
[OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility).

Next evidence: repeated live matches, original-log compression audit,
cloud-single/local-single/local-roles/memory ablations and sufficiently broad match
outcomes. Only afterwards consider SFT, then DPO or tactical RL.

Measured initial local setup and limitations: see [VALIDATION.md](VALIDATION.md).


## Action contract v6

`action_contract_version=role-actions-v6-targets` identifies this version in run_start and
per-call metrics. Production is limited to place/remove/train_units/upgrade_units/
resupply_turrets; combat to command_units/command_core_unit. All actions require actual
API fields and types. Turrets are built with place + block + coordinates (or a compatible
observed placement_option_id), never place_turret/turret_type. Coordinate and reference
forms are preserved where the API supports them; target/rally coordinates are bounded
by observed map dimensions when available. Named new squads are permitted with
explicit living IDs, and production can create rally squads; existing squads reuse
observed membership. No unit mix, build order or target priority is encoded.

The model returns required_resources:{} in structured mode. The compiler fills
per-proposal construction costs, plan cost times count, or resupply max_items as an
explicit upper budget. Removal and movement have no exposed immediate item cost.
The executor recomputes costs from the latest facts and ignores untrusted model ledger
amounts. Unknown costs fail closed. It does not claim a resupply budget equals the
actual amount transferred, nor reserve the whole core inventory for strategic wishes.

An invalid role/action type, missing action field or absent observed facility/unit/
upgrade reference can trigger exactly one correction. The correction sends only the
error and this role's actual API contract/compact reference options, not another copy
of raw state, board, cases or logs. Both attempts and errors are retained. A second
failure discards the role; transport errors and ordinary stale/busy/expired proposals
are not an unbounded retry path. No failed action is automatically mapped to another
API action. A valid response can still be deferred by latest-state checks or strategy.

For complete schema checks install the optional test extra (runtime remains stdlib):

```bash
python -m pip install '.[test]'
python -m unittest discover -s tests -q
```

The isolated Linux development run uses PYTHONPATH=.local/test-deps instead of changing
the user's Python environment. Without jsonschema, the independent schema tests are
explicitly skipped, while ordinary baseline/swarm tests still run.

## Current progress validation

Contract `role-actions-v6-targets` retains role-specific API schemas and grounding.
Only the audit-only omitted-field list is removed from role prompts; projected game
facts remain. Combat-to-production calls remain sequential for request/reply ordering.
Per-role bytes, tokens, cache and latency plus correction dispositions are logged.
See [VALIDATION.md](VALIDATION.md) for the 206-test result and actual Qwen3 14B
model-only runs; [WINDOWS.md](WINDOWS.md) describes the next actual-state Dry-run.

TTL is technical metadata with a single 7200-tick schema choice. Runtime normalization
retains raw response evidence and never changes the actual observation tick.
Duplicate identical preconditions are removed. `semantics.py` records heuristic
goal/action mismatch suspicions from observed structure capabilities without rejecting
or rewriting strategy. `outcome.py` reports generated/selected/executable/rejected
counts and a Dry-run success predicate after the single executor's latest preflight.

The v5 authority contract restores playing/paused/game_over and owned building
identities, and requests all production anchors via the shared compact_state option
(the baseline retains its default cap). authority.py derives supported waiting codes
from server facts; planning alone is rejected. Schema and board both enforce combat
request -> production reply. Bootstrap recovery is production-only, including when
an enemy gamma is visible. packing.py has a lossless inverse tested against both real
Windows views. Local launchers explicitly reserve 2400 output tokens by default and
log the budget, preventing accidental reuse of a large baseline response budget.

`limits.py` fixes the technical TTL and hard cap at7200 ticks (120 nominal seconds),
without rebasing observations. `targets.py` compiles model-chosen semantic target IDs
into the existing coordinate API, pins target identity/coordinates for latest-state
validation, and logs force/purpose/route/feasibility observations. Tactical coordinate
intents stay separate; no target or army size is chosen by the compiler. The replay
CLI supports --turn-index 2 for the third recorded turn; see VALIDATION.md for exact
commands and limitations of freezing a busy-factory observation.

The frozen replay's optional --candidate-review mode is an explicitly labeled diagnostic:
it asks each role with offered actions for one candidate and exercises model-selected
semantic targets. It never changes the state, frees a busy factory, picks a target,
or enables game submission. It is not enabled by the live runner and is not evidence
of autonomous willingness to act. Retain/report ordinary replay results separately.
