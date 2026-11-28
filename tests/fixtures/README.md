# Windows state regression fixtures

These JSON files contain game-state facts extracted from the supplied Windows
observations, not execution logs, model responses or authentication configuration.
They preserve the full game capability catalogs because truncation of those catalogs,
queue state and target references caused the reported failures.

- windows_initial_state.json: running, unpaused core-only state with ample resources
  and actual construction anchors; reproduces authority and universal-wait issues.
- windows_turn2_state.json: original turn=2 observation with one commandable dagger,
  enemy core (139,40) and a genuinely active training queue; reproduces semantic target
  mapping, latest-state validation and the frozen-queue distinction.

Tests do not require private .local files. If the original local log happens to be
present, one test also checks its unchanged checksum. Generated runs, native model
responses, model weights, private machine paths and case databases are not fixtures.
