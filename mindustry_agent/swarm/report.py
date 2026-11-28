"""Compare recorded provider usage and observed match progress without guessing tokens."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean, median

from ..learning import compact_action_outcome
from .cases import team_name


def observe_match(row: dict, matches: dict) -> None:
    state = row.get('state', {})
    if isinstance(state, dict) and state.get('episode_id') and isinstance(state.get('tick'), (int, float)):
        episode = str(state['episode_id'])
        stats = matches.setdefault(episode, {
            'episode_id': episode, 'first_observed_tick': state['tick'],
            'first_production_observed_tick': None, 'first_secure_control_observed_tick': None,
            'first_enemy_core_damage_observed_tick': None, 'result': None,
        })
        tick = state['tick']
        if (stats['first_production_observed_tick'] is None
                and any(q.get('completed', 0) > 0 for q in state.get('rts_training_queues', []))):
            stats['first_production_observed_tick'] = tick
        if (stats['first_secure_control_observed_tick'] is None and any(
                point.get('owner') == team_name(state) and point.get('capture_phase') == 'secure_owned'
                and not point.get('contested') for point in state.get('rts_control_points', []))):
            stats['first_secure_control_observed_tick'] = tick
        damaged = any(isinstance(c.get('health'), (int, float)) and c.get('max_health', 0) > c['health']
                      for enemy in state.get('enemy_teams', []) for c in enemy.get('cores', []))
        if damaged and stats['first_enemy_core_damage_observed_tick'] is None:
            stats['first_enemy_core_damage_observed_tick'] = tick
        if state.get('game_over') and state.get('result') in {'won', 'lost', 'draw'}:
            stats['result'] = state['result']
    # Baseline logs sometimes put rotation results directly on run_end.
    previous = row.get('previous_episode_result') or state.get('previous_episode_result', {})
    if previous and str(previous.get('episode_id')) in matches:
        stats = matches[str(previous['episode_id'])]
        if row.get('result') in {'won', 'lost', 'draw'}:
            stats['result'] = row['result']
        elif previous.get('winner') and team_name(state):
            stats['result'] = 'won' if previous['winner'] == team_name(state) else 'lost'


def count_receipts(actions, results, counters):
    for result in results:
        success = result.get('ok') is True
        counters['ok_actions' if success else 'failed_or_unknown_actions'] += 1
        index = result.get('index')
        if type(index) is int and 0 <= index < len(actions):
            # Reuse shared semantic no-effect detection, one receipt at a time so
            # the prompt example cap in compact_action_outcome cannot undercount.
            outcome = compact_action_outcome(None, {'actions': [actions[index]]},
                                             {'results': [{**result, 'index': 0}]}, 0)
            counters['known_no_effect_actions'] += outcome['no_effect_count']


def summarize(paths: list[Path]) -> dict:
    samples: dict[str, list[dict]] = {}
    turns, invalid_lines = 0, 0
    runs = []
    execution = {'requested_proposals': 0, 'rejected_proposals': 0, 'submitted_actions': 0,
                 'ok_actions': 0, 'failed_or_unknown_actions': 0, 'coordination_conflicts': 0,
                 'known_no_effect_actions': 0, 'emergency_batches': 0}
    execution.update(strategic_stalls=0, progress_recoveries=0, progress_correction_calls=0)
    for path in paths:
        matches = {}
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    invalid_lines += 1
                    continue
                if not isinstance(row, dict):
                    continue
                observe_match(row, matches)
                if row.get('kind') not in {'turn', 'turn_discarded'}:
                    continue
                turns += row['kind'] == 'turn'
                metrics = row.get('metrics', [])
                if 'llm_usage' in row:
                    metrics = [{'role': 'single', 'usage': row['llm_usage'],
                                'latency_seconds': row.get('llm_latency_seconds')}]
                for metric in metrics:
                    samples.setdefault(metric['role'], []).append(metric)
                    execution['progress_correction_calls'] += metric.get('correction_kind') == 'progress'
                progress = row.get('progress_check', {}).get('status')
                execution['strategic_stalls'] += progress == 'strategic_stall'
                execution['progress_recoveries'] += progress == 'recovery_proposed'
                execution['requested_proposals'] += len(row.get('proposals', []))
                execution['coordination_conflicts'] += len(row.get('coordination_conflicts', []))
                execution['rejected_proposals'] += len(row.get('arbitration_rejected', []))
                batches = [row.get('execution', {})] + row.get('emergency_executions', [])
                execution['emergency_batches'] += len(row.get('emergency_executions', []))
                if 'action_response' in row:
                    execution['submitted_actions'] += len(row.get('decision', {}).get('actions', []))
                    count_receipts(row.get('decision', {}).get('actions', []),
                                   row['action_response'].get('results', []), execution)
                for result in batches:
                    execution['rejected_proposals'] += len(result.get('rejected', []))
                    if result.get('submitted'):
                        execution['submitted_actions'] += len(result.get('actions', []))
                    count_receipts(result.get('actions', []), result.get('response', {}).get('results', []), execution)
                    # Unknown receipts are explicit in action_outcomes, but absent
                    # from response.results. Count each missing index once.
                    returned = {r.get('index') for r in result.get('response', {}).get('results', [])}
                    execution['failed_or_unknown_actions'] += sum(
                        outcome['action_index'] not in returned for outcome in result.get('action_outcomes', []))
        runs.append({'path': str(path), 'episodes': list(matches.values())})
    roles = {}
    for role, metrics in samples.items():
        def values(key):
            return [m[key] for m in metrics if isinstance(m.get(key), (int, float))]
        tokens = [(m.get('usage') or {}).get('prompt_tokens') for m in metrics]
        tokens = [value for value in tokens if isinstance(value, (int, float))]
        latency = values('latency_seconds')
        validation = [m['valid'] for m in metrics if type(m.get('valid')) is bool]
        roles[role] = {
            'calls': len(metrics), 'prompt_token_samples': len(tokens),
            'mean_prompt_tokens': mean(tokens) if tokens else None,
            'median_latency_seconds': median(latency) if latency else None,
            'mean_input_json_bytes': mean(values('input_json_bytes')) if values('input_json_bytes') else None,
            'schema_validation_samples': len(validation),
            'schema_valid_rate': sum(validation) / len(validation) if validation else None,
            'mean_view_metadata_bytes_removed': mean(values('view_metadata_bytes_removed')) if values('view_metadata_bytes_removed') else None,
        }
    return {'turns': turns, 'invalid_json_lines': invalid_lines, 'roles': roles,
            'execution': execution, 'runs': runs,
            'note': 'Provider tokens only; null means unavailable. Baseline usage may include repair calls. '
                    'Milestones are first OBSERVATIONS, not exact event times; null means unobserved. '
                    'No-effect detection covers shared known receipt semantics, not all strategic ineffectiveness. '
                    'Acceptance and observational cases do not establish causal strategy benefit.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', nargs='+', type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.logs), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
