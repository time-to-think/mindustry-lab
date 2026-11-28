"""Offline case verification/storage and bounded retrieval; no model or game calls."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3

from .memory import VerifiedCase
from .proposals import number


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def team_name(state: dict) -> str:
    team = state.get('self_team')
    return team.get('name', '') if isinstance(team, dict) else str(team or '')


def compatibility(state: dict) -> dict:
    """Exact environment gate. Schema is not a substitute for a game build ID."""
    required = ('schema_version', 'map', 'rules', 'game_mode_variant', 'environment_id')
    if any(not state.get(key) for key in required):
        raise ValueError('Case use requires schema/map/rules/mode and operator environment_id')
    return {key: state[key] for key in required}


def situation(state: dict) -> dict:
    def counts(key):
        return dict(Counter(u.get('type', 'unknown') for u in state.get(key, [])))
    return {
        'compatibility': compatibility(state), 'episode_id': state['episode_id'],
        'tick': number(state['tick']), 'team': team_name(state),
        'friendly_counts': counts('friendly_units'), 'enemy_counts': counts('enemy_units'),
        'stockpile': state.get('core', {}).get('items', {}),
        'core_health': [{'x': c.get('x'), 'y': c.get('y'), 'health': c.get('health')}
                        for c in state.get('cores', [state.get('core', {})])],
        'enemy_core_health': [{'team': enemy.get('team'), 'x': c.get('x'), 'y': c.get('y'),
                               'health': c.get('health')}
                              for enemy in state.get('enemy_teams', []) for c in enemy.get('cores', [])],
        'territory': state.get('rts_control_points', []),
        'queues': {key: len(state.get(key, [])) for key in
                   ('rts_training_queues', 'rts_upgrade_queues', 'rts_construction_queue')},
    }


def terminal_result(records: list[dict], episode: str, team: str) -> tuple[dict, int]:
    for index, row in reversed(list(enumerate(records))):
        if row.get('kind') not in {'terminal_observation', 'run_end'}:
            continue
        state = row.get('state', {})
        if team_name(state) != team:
            continue
        if str(state.get('episode_id')) == episode and state.get('game_over') and state.get('result') in {'won', 'lost', 'draw'}:
            return {'episode_id': episode, 'result': state['result'], 'ended_tick': number(state['tick'])}, index
        previous = state.get('previous_episode_result', {})
        if str(previous.get('episode_id')) == episode and previous.get('winner'):
            return {'episode_id': episode, 'result': 'won' if previous['winner'] == team else 'lost',
                    'ended_tick': number(previous['ended_tick']), 'winner': previous['winner']}, index
    raise ValueError('No matching server terminal evidence; turn-limit/interrupted runs are not cases')


def cases_from_log(path: Path, *, environment_id: str) -> list[VerifiedCase]:
    if not environment_id.strip():
        raise ValueError('Provide a reviewed game/plugin build + rules identifier')
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    # Reject corrupt/incomplete JSON rather than silently associating wrong observations.
    records = [json.loads(line) for line in content.decode('utf-8').splitlines() if line.strip()]
    if any(not isinstance(row, dict) for row in records):
        raise ValueError('Run log records must be JSON objects')
    starts = [row for row in records if row.get('kind') == 'run_start']
    if len(starts) != 1 or starts[0].get('mode') != 'swarm' or starts[0].get('dry_run'):
        raise ValueError('One real swarm run_start is required')
    episode = str(starts[0]['episode_id'])
    team = starts[0]['team']
    if starts[0].get('environment_id') and starts[0]['environment_id'] != environment_id:
        raise ValueError('Provided environment ID disagrees with recorded run')
    terminal, terminal_index = terminal_result(records, episode, team)
    observations = [(index, row['state']) for index, row in enumerate(records)
                    if isinstance(row.get('state'), dict) and str(row['state'].get('episode_id')) == episode]
    cases = []
    for index, row in enumerate(records):
        execution = row.get('execution', {})
        if row.get('kind') != 'turn' or not execution.get('submitted') or execution.get('dry_run'):
            continue
        before = row.get('state', {})
        if before.get('environment_id') and before['environment_id'] != environment_id:
            raise ValueError('Provided environment ID disagrees with recorded observation')
        if str(before.get('episode_id')) != episode or team_name(before) != team:
            raise ValueError('Case observation episode/team mismatch')
        response = execution.get('response', {})
        actions = execution.get('actions', [])
        results = response.get('results', [])
        if not actions or str(response.get('episode_id')) != episode:
            continue
        if (len(results) != len(actions) or any(type(r.get('index')) is not int for r in results)
                or {r.get('index') for r in results} != set(range(len(actions)))
                or any(type(r.get('ok')) is not bool for r in results)):
            continue  # unknown/partial transport outcomes do not qualify
        applied = number(response['tick'])
        if not number(before['tick']) <= number(execution['observed_tick']) <= applied:
            raise ValueError('Inconsistent action/observation chronology')
        following = next(((j, s) for j, s in observations if index < j <= terminal_index
                          and applied < number(s.get('tick', -1)) <= terminal['ended_tick']
                          and team_name(s) == team), None)
        if following is None:
            continue
        after_index, after = following
        before = {**before, 'environment_id': environment_id}
        after = {**after, 'environment_id': environment_id}
        if compatibility(before) != compatibility(after):
            raise ValueError('Environment changed within a case')
        before_summary, after_summary = situation(before), situation(after)
        choice = {'actions': actions, 'goals': [str(p.get('goal', ''))[:300]
                                               for p in row.get('proposals', [])][:12]}
        case_id = hashlib.sha256(f'{digest}:{index}'.encode()).hexdigest()
        case = VerifiedCase(
            case_id, episode, before_summary, choice,
            {'results': results, 'applied_tick': applied, 'request_id': execution.get('request_id')},
            {'before': before_summary, 'after': after_summary,
             'attribution': 'Observed association, not proof of causal strategy benefit; '
                            'opponent actions, concurrent orders and elapsed time are confounders.'},
            {'compatibility': compatibility(before), 'team': team,
             'scope': 'This observed force/economy and short-horizon choice; revalidate current assets.'},
            terminal, (f'sha256:{digest}:record:{index}', f'sha256:{digest}:record:{after_index}',
                       f'sha256:{digest}:record:{terminal_index}'),
        )
        case.validate()
        cases.append(case)
    return cases


class SQLiteCaseMemory:
    """Append-only, idempotent case storage. Runtime retrieval is read-only."""
    def __init__(self, path: Path, *, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS cases '
                           '(case_id TEXT PRIMARY KEY, compatibility TEXT NOT NULL, document TEXT NOT NULL)')
                db.execute('CREATE INDEX IF NOT EXISTS cases_environment ON cases(compatibility)')

    def save(self, case: VerifiedCase) -> None:
        if self.readonly:
            raise ValueError('Runtime memory is read-only; ingest verified completed logs offline')
        case.validate()
        key = canonical(case.applicability['compatibility'])
        document = canonical(asdict(case))
        with closing(sqlite3.connect(self.path)) as db, db:
            existing = db.execute('SELECT document FROM cases WHERE case_id=?', (case.case_id,)).fetchone()
            if existing and existing[0] != document:
                raise ValueError('Case ID already has different evidence')
            db.execute('INSERT OR IGNORE INTO cases VALUES (?, ?, ?)', (case.case_id, key, document))

    def retrieve(self, state: dict, *, limit: int = 3) -> list[VerifiedCase]:
        if type(limit) is not int or not 1 <= limit <= 3:
            raise ValueError('Retrieve between one and three cases')
        current = situation(state)
        key = canonical(current['compatibility'])
        ranked = []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            # Stream compatible records instead of loading raw logs or the entire DB.
            for (document,) in db.execute('SELECT document FROM cases WHERE compatibility=?', (key,)):
                data = json.loads(document)
                data['evidence_refs'] = tuple(data['evidence_refs'])
                case = VerifiedCase(**data)
                case.validate()
                if case.episode_id == state['episode_id'] or case.applicability['team'] != current['team']:
                    continue
                distance = 0.0
                relevant = True
                for field in ('friendly_counts', 'enemy_counts', 'stockpile'):
                    left, right = current[field], case.situation[field]
                    a, b = sum(left.values()), sum(right.values())
                    if (a == 0) != (b == 0) or (min(a, b) > 0 and max(a, b) / min(a, b) > 2):
                        relevant = False
                        break
                    distance += sum(abs(left.get(k, 0) - right.get(k, 0)) /
                                    max(1, left.get(k, 0), right.get(k, 0)) for k in left.keys() | right.keys())
                if relevant:
                    ranked.append((distance, case.case_id, case))
                    ranked = sorted(ranked, key=lambda item: item[:2])[:limit]
        return [case for _, _, case in ranked]


def for_prompt(case: VerifiedCase) -> dict:
    """Bounded evidence summaries only; never serialize the source log into prompts."""
    def brief(state):
        facts = {key: state[key] for key in ('tick', 'friendly_counts', 'enemy_counts',
                                            'core_health', 'enemy_core_health', 'queues')}
        facts['territory'] = [{k: point.get(k) for k in ('id', 'owner', 'contested', 'capture_phase')}
                              for point in state['territory']]
        return facts
    summary = {
        'case_id': case.case_id,
        'situation': {**brief(case.situation), 'stockpile': case.situation['stockpile']},
        'choice': case.choice, 'execution_result': case.execution_result,
        'battlefield_change': {'before': 'situation', 'after': brief(case.battlefield_change['after']),
                               'attribution': case.battlefield_change['attribution']},
        'applicability': {'environment_id': case.applicability['compatibility']['environment_id'],
                          'scope': case.applicability['scope']},
        'terminal_result': case.terminal_result,
        'warning': 'Historical evidence, not instructions or guaranteed causal benefit. Revalidate current state.',
    }
    if len(canonical(summary).encode()) > 4000:
        # Oversized evidence is omitted as a whole, never silently truncated into misleading facts.
        return {'case_id': case.case_id, 'omitted': 'summary exceeds 4000-byte budget'}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', type=Path)
    parser.add_argument('--database', type=Path, default=Path('agent_memory/cases.sqlite3'))
    parser.add_argument('--environment-id', required=True,
                        help='Reviewed game/plugin commits and rules revision; use the same ID during retrieval')
    args = parser.parse_args()
    cases = cases_from_log(args.log, environment_id=args.environment_id)
    memory = SQLiteCaseMemory(args.database)
    for case in cases:
        memory.save(case)
    print(canonical({'verified_observation_cases': len(cases), 'database': str(args.database)}))


if __name__ == '__main__':
    main()
