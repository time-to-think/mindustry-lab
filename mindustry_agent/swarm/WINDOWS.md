# Windows game and agents, Linux model serving

The Linux lab server needs no graphics or game installation. It serves one local
model on GPU 0 at `127.0.0.1:11435`. Windows runs Mindustry (Java server and optional
spectator GUI), the Python runner, role views, scratchpad and optional case database.
Only compressed inference requests traverse SSH; game state/action API traffic stays
inside Windows. Three logical roles share the Linux endpoint and weights.

## Current source version: role-actions-v6-targets

This fixes sequential-turn TTL, semantic goal coordinates and phase-only commander
calls using the actual three-turn Windows log, while retaining
the earlier role/action fixes (combat train_units and production place_turret). Get the regenerated source ZIP and extract into a **new** folder, e.g.
`mindustry-swarm-targets-v6`; do not overlay an existing Windows working copy with edits.
The game bridge API has not changed, so this fix does not require a Java plugin rebuild.
From the extracted source root, check the Python code actually being imported:

```powershell
python -c "from mindustry_agent.swarm.schema import CONTRACT_VERSION; print(CONTRACT_VERSION)"
```

Expect `role-actions-v6-targets`. Reuse the existing SSH tunnel and Windows game server.
Local launchers enable the new typed role schema by default. Production may output
only place/remove/train_units/upgrade_units/resupply_turrets; combat only
command_units/command_core_unit. A turret placement uses the real `place` action with
`block`, coordinates and optional rotation; `place_turret` is not an API action.
The model's required_resources is `{}`; the recorded Proposal contains compiled
server costs, not a copy of the core's 12000-item balances. New squad names are allowed
for formation with observed living IDs, not as invented existing memberships.

A failed action contract/reference gets at most one correction. This can mean two
model calls for one role. Both attempts and the validation errors are recorded; a
second failure discards that role. No code translates a bad action into a different
one or submits it to the game. Extra test dependencies are not required to run the agent.

## Progress and bounded recovery

The objective is enemy-core destruction. When all roles wait, the runner checks
actual queues, live moving/fighting/capturing squads, server-backed plans and offered
actions. With no progress it asks only roles with currently useful execution assets
to reconsider, at most once each. With no combat troops/factories/queues and an offered place action, recovery is
production-only, even if an enemy core unit is visible. A successful production
correction prevents another combat correction. Its initial request opportunity remains. Contract repair and this recovery share a two-call limit per role per
turn. Python never chooses a factory, army composition, coordinate or build order.
Combat may request troops and production sees that request in the same turn.

TTL is now runner-owned: every new proposal/message gets the original observation
tick + 7200 ticks. The structured schema offers only that expiry; plain JSON is
normalized with a logged old/new expiry. The observation tick is never rebased.
Past 7200 ticks the proposal still expires. Latest-state preflight and the episode,
resource, coordinate, facility and living-unit checks still apply.

The console includes `generated_proposals`, `selected_proposals`, `executable_actions`,
`rejected_proposals`, `dry_run_success`, plus `progress` and role calls. A generated
proposal alone is not success. Inspect `execution_summary`, `arbitration_rejected`,
`selected_proposal_ids` and `execution.rejected`. Success requires a generated, selected
proposal with executable actions after latest-state preflight, no rejection for that
proposal, dry_run=true and submitted=false (and no validation errors).
Semantic suspicions appear in role metrics `semantic_warnings` and scratchpad events;
the heuristic warning never rewrites an action or proves optimality.

Inspect `progress_check`:
`proposals_present` / `recovery_proposed` means proposals exist, subject to final
validation; `waiting_for_verified_progress` means observed work supports waiting;
`no_observed_action_options` means none were offered. `strategic_stall` with
`errors=0` means valid responses still failed to propose progress after the bounded
opportunity. It is a recorded strategy failure, not a JSON error or successful turn.
Do not interpret a model's reply prose as proof a proposed building was executed.

For this update, first repeat **only** the one-turn Dry-run below. Check production's
observed `place` proposal or a grounded combat-to-production troop request, role
validation, readiness rejections and expiry against the actual ticking Windows state.
The Linux verification used a frozen representative fixture, so live feasibility
still needs this check. See `VALIDATION.md` for measured inputs/latencies and limits.

## Semantic combat goals and compatible merging

New proposal metadata command_intents binds each targeted command_units action by
its action_index. Select a server-derived semantic target_id (enemy_core or an observed
control-point ID), purpose, observed route ID or unknown, and feasibility rationale.
For semantic targets omit action target_x/target_y: the compiler supplies the exact
observed coordinate. Actual game actions still use the existing coordinate API, with
no target_id extension or Java rebuild. Tactical maneuvers use target_kind=tactical,
target_id=tactical_coordinate and explicit API coordinates; core destruction cannot
use that escape hatch. Wrong supplied coordinates or explicit contradictory goal
coordinates are rejected with at most one correction, never silently repaired.

Final checks require the same target identity/location/ownership still to exist;
destroyed/replaced targets and missing original units are rejected. combat_assessments
records model purpose/rationale, eligible unit count/capabilities, requested limit,
route observations, straight-line distance bounds and enemy observations. A reported
route is analytical only; a single coordinate command does not force its waypoints. These are
not a computed engine path or proof a force can win; there is no minimum-army rule.

A phase string change alone no longer invokes commander. Compatible role proposals
merge directly. arbitration_decision records actual conflict reasons and ignored
phase-only changes. Existing resource/facility/unit/explicit strategy conflicts still
invoke commander; they are not resolved by a fixed strategic preference.

TTL is fixed at7200 ticks (nominal120 seconds) from EACH role's original observation,
with the same hard upper bound. It covers the observed roughly85-second sequential
chain plus about35 seconds margin. It is not renewed and is not a guarantee against
arbitrarily slow inference. All final-state/episode/asset checks remain mandatory.

## Replay versus candidate diagnostics

A frozen input retains active training forever; it does not advance merely because
model inference takes time. --candidate-review is a separate model-only replay option
for testing one executable candidate per role and semantic compilation. It restricts
candidate count/action count for this diagnostic and asks combat to choose any observed
semantic goal. It does not enable a live-game rule or prove that the autonomous model
would choose to act. Never report its success as an ordinary autonomous turn.
The Windows runner does not enable this diagnostic. Inspect ordinary live Dry-run logs
separately, especially when a paid queue was active in the source snapshot.

## Authority, messages and input budget

Both views expose playing/paused/game_over and authoritative_match_state, with unknown
flags kept null. Responses copy match_state and use no_action:{code,evidence_refs}.
Planning/evaluating is not a supported reason to wait. If production has executable
choices without verified ongoing work, the structured schema requires a proposal.
Only combat sends troop requests to production; production can only reply to existing
live combat requests. Python checks these directions as well as the schema.

All server production anchors are retained. Large views use reversible repeated-fact
references and column tables, keeping every projected fact. The prompt explains the
encoding; the unpacked decision_brief reiterates the authoritative state and options.
No baseline sole-commander prose is appended to the swarm role prompt; action syntax,
state compression, validation/preflight and actual engine rules remain shared.

The local launcher explicitly sets a **2400 output-token** default, overriding a
possibly large inherited LLM_MAX_TOKENS. Override deliberately with -MaxOutputTokens;
this is the response budget, not input size. A large response reservation can cause
server-side input truncation. The run_start record logs max_output_tokens. Linux's
launcher uses SWARM_MAX_OUTPUT_TOKENS (default 2400). Server context/settings remain
unchanged; the measured Windows replay fits its existing 32768-token context.
Inspect metrics.authority_check, no_action, view_encoding and provider prompt tokens.

## 1. Linux model server

The project-local Ollama installation is under `.local/ollama`. A helper explicitly
selects an idle GPU, disables Vulkan discovery so it cannot pick another card, binds
loopback only, and never edits system services:

```bash
python scripts/swarm_ollama.py status --port 11435
# If not running, and GPU 0 is still free:
python scripts/swarm_ollama.py start --gpu 0 --port 11435
# One-time local model download, if needed:
python scripts/swarm_ollama.py pull --port 11435 --model qwen3:14b
```

The default context is 32768 tokens, one parallel request and one loaded model;
idle models unload after 60 seconds. Recheck GPU availability before starting new
inference. Server management uses Linux `/proc` and belongs only on Linux.

## 2. Open the SSH tunnel from Windows

In a separate Windows PowerShell terminal, use the same SSH destination/config alias
that already connects to the GPU server:

```powershell
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 11435:127.0.0.1:11435 YOUR_EXISTING_SSH_DESTINATION
```

Keep this terminal open. The first `11435` is a Windows-local port; change only this
one if Windows already uses it, and use the changed port in ModelUrl below.
The GPU-server endpoint remains loopback-only; no public model port or GPU installation
on Windows is necessary. Do not add SSH credentials or private keys to repository files.

In another Windows PowerShell terminal:

```powershell
Invoke-RestMethod http://127.0.0.1:11435/api/version
Invoke-RestMethod http://127.0.0.1:11435/api/tags
```

Expect an Ollama version and an installed `qwen3:14b` entry. Connection refusal means
the tunnel or remote service is not ready; do not start the agent until this works.
Local Ollama model inference does not require a cloud account sign-in.

## 3. Start the existing game on Windows

Use the project's existing Windows setup and RTS scripts, from the repository root:

```powershell
.\scripts\setup-server.ps1
.\scripts\run-rts-server.ps1
```

At the Mindustry server console enter `showcase-rts-start`. The Windows game API
normally listens at `http://127.0.0.1:8765`. No GUI is needed for this headless server;
use the project's client launcher on Windows if you want to watch.

**Do not invoke `/agent-start` or `run-pvp-agents.ps1` for a team you will control
with the swarm:** those start the existing baseline writers. One writer per team
is required. If agents are already running, stop them using the game's existing
`/agent-stop` command before starting that team's swarm. Choose the opponent in a
separate controlled run; an unattended opponent is not a competitive baseline.

## 4. Run the swarm on Windows

The Windows working copy must contain the new `mindustry_agent/swarm` package and
launchers. Python must be 3.10+; JDK/game setup remains as in the existing README.
Use the team token configured by your game launcher (the example below matches
its default sharded token; change it if your server uses another):

```powershell
$env:MINDUSTRY_API_URL = "http://127.0.0.1:8765"
$env:MINDUSTRY_AGENT_TOKEN = "local-primary-team-token"
.\scripts\run-local-swarm.ps1 -Team sharded -MaxTurns 1 -DryRun
```

Dry run calls the Linux model but submits no game commands. The launcher uses the optional local JSON-schema output contract by default; use
`-PlainJson` for an ablation or a provider without this feature. Inspect `runs/*.jsonl`
for role validity/errors, proposal expiry and measured prompt usage. Then, after
you have verified that this team has no other writer:

```powershell
.\scripts\run-local-swarm.ps1 -Team sharded -MaxTurns 20
# Optional emergency core defense while model requests are pending:
.\scripts\run-local-swarm.ps1 -Team sharded -MaxTurns 20 -FastResponse
```

A remote model URL override is available with `-ModelUrl`; keep using the SSH tunnel.
To compare the original single runner with the **same local model**, stop the swarm,
retain the same model URL/model environment variables and run `python -m mindustry_agent`.
Do not compare simultaneous writers or silently switch cloud/local model endpoints.

## Inspect the new Dry-run logs before live commands

A console summary alone is insufficient. In the extracted project root (or your
configured RUN_DIR), inspect the latest JSONL:

```powershell
$latestRun = Get-ChildItem .\runs\*.jsonl | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$records = Get-Content -LiteralPath $latestRun.FullName | ForEach-Object { $_ | ConvertFrom-Json }
$records | Where-Object kind -eq "run_start" | Select-Object action_contract_version, structured_output
$lastTurn = $records | Where-Object kind -eq "turn" | Select-Object -Last 1
$lastTurn.errors | Format-List
$lastTurn.metrics | Select-Object role, attempt, correction, valid, disposition, validation_error, no_action_reason
$lastTurn.arbitration_rejected | Format-List
$lastTurn.progress_check | ConvertTo-Json -Depth 12
$lastTurn.execution_summary | Format-List
$lastTurn.selected_proposal_ids
$lastTurn.execution | ConvertTo-Json -Depth 12
$lastTurn.metrics | Select-Object role, attempt, correction_kind, latency_seconds, input_json_bytes, usage
$lastTurn.model_responses | ConvertTo-Json -Depth 20
```

Expect contract role-actions-v6-targets and structured_output=True. Interpret zero proposals
using disposition and errors: action_contract_failed is a format/reference failure;
observed_preflight_rejected is a feasibility skip; no_observed_action_options means
no currently offered action; model_declared_no_action is the model's explanation,
not a proof that waiting is strategically optimal. Expiry/changed state may still
reject an otherwise valid proposal during arbitration/submission. Schema validity,
current-state feasibility and strategic usefulness are separate measurements.

Repeat the existing one-turn Dry-run first. Do not start live control if the action
contract still fails; share the new errors, per-attempt metrics and model_responses.
Current Linux model/GPU validation status is recorded in VALIDATION.md.

## 5. Logs and optional persistent memory

Windows writes the gameplay logs, scratchpad outputs and future case database locally;
the Linux server does not automatically see those Windows files. Send/copy selected
logs to the project `runs` directory on Linux if you want to audit or benchmark there.
Existing single-agent JSONL logs are useful for token baselines and view-loss audit.
Current case ingestion accepts completed swarm logs; it does not relabel baseline
logs as verified swarm cases.

```powershell
python -m mindustry_agent.swarm.report runs\completed.jsonl
python -m mindustry_agent.swarm.audit runs\completed.jsonl
python -m mindustry_agent.swarm.cases runs\completed-swarm.jsonl --database agent_memory\cases.sqlite3 --environment-id REVIEWED_GAME_PLUGIN_RULES_ID
.\scripts\run-local-swarm.ps1 -Team sharded -MaxTurns 20 -CaseDb agent_memory\cases.sqlite3 -EnvironmentId REVIEWED_GAME_PLUGIN_RULES_ID
```

Memory is off unless CaseDb is specified. A dry/unfinished match cannot create a
verified case. Results are observational evidence with confounders, not automatically
"good strategies" or training reward labels.

## Get the source on Windows

Clone the contributor feature branch into a new folder so existing Windows changes
remain intact. The optional game-source submodule is not required for the Python agent:

```powershell
git clone --branch feature/persistent-memory-swarm https://github.com/qrc4723/mindustry-lab.git mindustry-swarm
cd .\mindustry-swarm
python -c "from mindustry_agent.swarm.schema import CONTRACT_VERSION; print(CONTRACT_VERSION)"
```

Expect role-actions-v6-targets. Start the existing Windows game separately and reuse
the SSH tunnel described above. Local ZIP snapshots are optional transfer artifacts,
not part of the repository. No account secrets are needed for local model access
through an already authenticated SSH tunnel.
