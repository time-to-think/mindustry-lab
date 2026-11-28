"""Offline input-size measurements and invariants for recorded battlefield states."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .views import json_bytes, role_view, state_for_swarm


def audit_state(raw: dict) -> dict:
    state = state_for_swarm(raw)
    production, combat = role_view(state, 'production'), role_view(state, 'combat')
    errors = []
    for field in ('friendly_units', 'enemy_units'):
        table = combat[field]
        decoded = [dict(zip(table['columns'], row)) for row in table['rows']]
        source = raw.get(field, [])
        if len(decoded) != len(source):
            errors.append(f'{field}: lost rows')
        for original, row in zip(source, decoded):
            if any(row.get(key) != original.get(key) for key in table['columns']):
                errors.append(f'{field}: altered tactical facts for {original.get("id")}')
    for field in ('core', 'cores', 'rts_control_points', 'recent_combat_losses'):
        for view in (production, combat):
            if view.get(field) != state.get(field):
                errors.append(f'{field}: shared evidence lost')
    for field in ('offensive_production', 'rts_construction_queue', 'rts_training_queues',
                  'rts_upgrade_queues', 'rts_production_placement_options'):
        if production.get(field) != state.get(field):
            errors.append(f'{field}: production evidence lost')
    for observed, projected in zip(raw.get('enemy_teams', []), combat.get('enemy_teams', [])):
        table = projected['building_table']
        expected = [[b.get(key) for key in table['columns']] for b in observed.get('buildings', [])]
        if table['rows'] != expected:
            errors.append('enemy structure targets lost')
    return {'episode_id': raw.get('episode_id'), 'tick': raw.get('tick'), 'errors': errors,
            'raw_bytes': json_bytes(raw), 'common_bytes': json_bytes(state),
            'production_view_bytes': json_bytes(production), 'combat_view_bytes': json_bytes(combat),
            'note': 'Bytes, not tokens; invariant success does not prove strategic sufficiency.'}


def states_from_logs(paths):
    for path in paths:
        with Path(path).open(encoding='utf-8') as stream:
            for index, line in enumerate(stream, 1):
                row = json.loads(line)
                if row.get('kind') == 'turn' and isinstance(row.get('state'), dict):
                    yield str(path), index, row['state']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', nargs='+', type=Path)
    args = parser.parse_args()
    failures = 0
    for path, line, state in states_from_logs(args.logs):
        report = {'path': path, 'line': line, **audit_state(state)}
        failures += bool(report['errors'])
        print(json.dumps(report, ensure_ascii=False))
    if failures:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
