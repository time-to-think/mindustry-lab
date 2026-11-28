# Validation: role-actions-v6-targets

This document distinguishes offline regression tests, Linux model-only experiments
and Windows gameplay reports. API acceptance is not proof of strategic effectiveness.

## Publication checks

The complete baseline and swarm suite passed: **206 tests, 0 failures, 0 errors,
0 skips**. Exact command used in the existing Linux checkout:

```bash
PYTHONPATH=.local/test-deps python -m unittest discover -s tests -q
```

The local PYTHONPATH points only to an isolated optional test dependency installation.
Portable fresh-clone equivalent:

```bash
python -m pip install -e ".[test]"
python -m unittest discover -s tests -q
```

A clean export of the staged sources, without ignored logs, runtimes, weights or
case databases, also passed all 206 tests with zero skips. Python compilation, Bash
syntax and git diff whitespace checks passed. Tests use fixtures/mocks and temporary
SQLite files; they require **no GPU, model endpoint or running game server**. PowerShell
launcher contracts are checked, but PowerShell was not executed on Linux.

Coverage includes the original single-agent runner; shared API/schema synchronization;
role permissions and request/reply direction; bounded correction; expiry/episode/
resource/facility/unit/precondition checks; semantic target compilation and mismatch
rejection; conflict-only arbitration; one-batch execution; emergency polling; scratchpad
revisions; terminal-case chronology, restart/idempotency and read-only retrieval;
lossless projection/packing; and replay/evaluation tools.

## Windows live smoke: operator report

The operator reports the following checks in the actual Windows game using Qwen3 14B:

- Successful ground-factory construction and dagger production.
- A command for three daggers toward enemy core **(139,40)**, alongside an order to
  train three additional daggers.
- Latest-state validation passed; **both submitted actions returned ok=true**.

This is a later live gameplay/API report supplied by the operator. Its new execution
log was not independently re-audited on Linux during publication. Earlier copied logs
support the repair/replay evidence below, rather than this later three-unit result.
Neither the live smoke nor accepted orders establish a win or good force composition.
A **complete PvP match against DeepSeek remains unverified**.

## Linux model-only experiments

Existing Qwen3 14B serving at loopback port 11435 was reused for previous experiments,
under permission for small shared-GPU inference. No model inference, GPU allocation,
model download or game action is part of the publication test pass above. Model
weights and runtime binaries are not included in Git.

Synthetic initial-state probes were labeled synthetic and are not match samples.
Later tests used the actual recorded Windows turn=2 state, tick 1462113.9873621992.
That snapshot contains one commandable dagger and an active paid training queue with
14.412 seconds remaining. A frozen replay never completes that queue, regardless of
model wall time. State-only regression fixtures are documented in tests/fixtures/README.md;
raw execution and model-response logs are not included.

| Result | Ordinary frozen replay | Explicit candidate diagnostic |
| --- | ---: | ---: |
| Generated / selected / executable / rejected | 0 / 0 / 0 / 0 | 2 / 2 / 2 / 0 |
| dry_run_success | false | true |
| Role calls / commander calls | 2 / 0 | 2 / 0 |
| Total wall seconds | 58.430 | 88.108 |
| Game submissions | 0 | 0 |

| Mode / role | Seconds | Input tokens | Cached input | Output tokens |
| --- | ---: | ---: | ---: | ---: |
| Ordinary / combat | 26.315 | 11803 | 0 | 134 |
| Ordinary / production | 31.926 | 25510 | 1688 | 140 |
| Candidate / combat | 42.992 | 11605 | 0 | 551 |
| Candidate / production | 44.921 | 25995 | 1688 | 401 |

The ordinary replay produced no proposals. Production inconsistently returned
code=acting with no actions; runtime marked its authority assessment invalid and
recorded unjustified_no_action. The progress check observed real ongoing training;
no invalid order was accepted. This was **not** a successful autonomous two-action run.

The separate --candidate-review diagnostic requests one candidate per role and
exercises a model-chosen semantic target, even if waiting is the preferred live
strategy. It is **not enabled by the live runner** and does not change source facts,
free a busy factory, pick a target for the model or submit game commands.

In that diagnostic, combat chose enemy_core with purpose=core_destroy. Its raw action
omitted coordinates; the compiler supplied **(139,40)**. Production chose to place an
additional ground-factory at (28,48), with observed cost copper 50 / lead 120 / silicon 80. It did
not train a nova immediately despite its prose referring to future nova production.
Both native responses passed independent JSON Schema, Proposal.parse, target/reference/
authority checks and observed/final preflight. The compatible pair was selected without
commander. This validates candidate compilation/merging, not autonomous willingness.
The later Windows operator report above is separate evidence.

To reproduce with a separately supplied execution log (not shipped in Git):

```bash
python -m mindustry_agent.swarm.dry_run runs/your-match.jsonl --turn-index 2 \
  --base-url http://127.0.0.1:11435/v1 --model qwen3:14b --max-tokens 2400 \
  --verify-json-schema --output runs/new-replay.json
# Add --candidate-review only for the separately labeled candidate diagnostic.
```

## Reproduced failures and safeguards

- Earlier production input was truncated by the model server from 36088 to 16386 tokens.
  Both role views now explicitly preserve playing/paused/game_over and owned cores;
  all 31 observed ground/air factory anchors survive the shared compressor. Large views
  use reversible fact references/tables, tested by full round-trip comparison. Swarm
  prompts omit baseline sole-commander prose while sharing API definitions/validators.
  Local launchers explicitly default to 2400 output tokens. The measured v6 requests
  fit the existing 32768-token context without new input-truncation warnings.
- A visible enemy gamma previously triggered redundant combat recovery. Empty-army,
  empty-factory/queue states with place choices now prioritize production recovery.
  Combat requests production; production only replies to valid live combat requests.
- An old combat proposal expired after 3600 ticks during an observed 83.764-second
  combat -> production -> commander chain (about 84.96 seconds including other work).
  The technical TTL/hard cap is now **7200 ticks**, about 120 seconds, from the actual
  observation. A 90-second regression remains executable; over-cap or changed-state
  proposals are rejected. No observation tick is rebased and no deadline renewed.
- In that old turn coordination_conflicts was empty; planning -> training phase text
  alone invoked commander. Phase-only changes are now ignored. Real resource,
  facility, unit, action-budget, explicit strategy and unmet-request conflicts still
  require arbitration. Compatible proposals are selected together by the single writer.
- Correct prose about enemy core(139,40) previously accompanied command(13,40).
  Model-selected command_intents now bind semantic IDs to observed coordinates. Wrong
  supplied/named coordinates fail with at most one correction. Changed/destroyed goals,
  ownership, dead original units and other latest-state failures are rejected. Target
  IDs remain proposal metadata; only the existing coordinate action API reaches Java.

## Limits and remaining evaluation

The fixed TTL is a freshness bound, not an action duration or guarantee under arbitrary
shared-GPU delay. Target identity, resources, units, factories, coordinates, conditions
and episode are revalidated immediately before submission. A late/obsolete proposal
must fail even with valid JSON and a longer TTL.

Combat assessment logs preserve force count/capabilities, requested limits, enemy
observations, purpose, route hypothesis, rationale and straight-line target distances.
In the diagnostic, one 150-health dagger targeted a 6000-health core defended by an
observed 220-health gamma, at straight-line distance 111.15. Its rationale asserted
reachability rather than establishing survival or sufficient damage. There is no
minimum-force rule. A lane hypothesis is **not an enforced engine waypoint path**.

Persistent case retrieval is **off by default**. Offline ingestion requires actual
execution receipts, later same-episode battlefield observations and a terminal result,
with matching environment/team provenance. It stores observational associations,
including failures, not causal strategy labels. Dry/unfinished runs cannot qualify.
No generated SQLite database, raw log, credential, local ZIP or model weight is shipped.

Still unverified: full DeepSeek PvP outcome; win rates; controlled cloud-single /
local-single / local-roles / memory ablations; strategic usefulness across maps;
peak GPU memory/throughput; SFT, DPO or reinforcement-learning effects. No tuning or
training result is claimed. GPU load/cache and the changing test inputs prevent a
controlled speedup claim from the reported latencies.
