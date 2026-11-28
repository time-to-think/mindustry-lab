from __future__ import annotations

import json
from typing import Any

from ..policy import compact_state

COMMON = {
    'episode_id', 'tick', 'self_team', 'playing', 'paused', 'authoritative_match_state', 'game_over', 'result', 'map', 'rules',
    'game_mode_variant', 'core', 'cores', 'core_defender', 'pvp_objective',
    'threat_summary', 'rts_battlefield', 'rts_control_points', 'rts_control_benefits',
    'rts_operational_summary', 'rts_action_availability', 'action_contract',
    'recent_combat_losses', 'recent_unit_combat',
}
PRODUCTION = {
    'offensive_production', 'rts_production_placement_options', 'rts_defense',
    'rts_construction_queue', 'rts_training_queues', 'rts_upgrade_queues',
    'rts_queue_history_summary', 'buildings', 'rts_squads',
}
COMBAT = {
    'friendly_units', 'enemy_units', 'enemy_teams', 'rts_squads',
    'recent_unit_command_receipts', 'rts_tactical_intelligence',
}


def state_for_swarm(raw: dict[str, Any]) -> dict[str, Any]:
    """Use the common policy, restoring full tactical rosters it currently truncates.

    Column tables remove repeated keys, not units. No spatial sampling can hide a
    flanking unit or drop an ID needed for an exact-membership command.
    """
    state = compact_state(raw, production_placement_limit=None)
    state['authoritative_match_state'] = {k: raw.get(k) for k in ('playing', 'paused', 'game_over')}
    state.update(state['authoritative_match_state'])
    for key in ('schema_version', 'environment_id'):
        if key in raw:
            state[key] = raw[key]
    if isinstance(raw.get('core_defender'), dict) and isinstance(state.get('core_defender'), dict):
        for key in ('mineable_resources', 'task_resource', 'task_target'):
            if key in raw['core_defender']:
                state['core_defender'][key] = raw['core_defender'][key]
    for key in ('friendly_units', 'enemy_units'):
        state[key] = [
            {field: unit.get(field) for field in (
                'id', 'type', 'team', 'x', 'y', 'health', 'max_health', 'commandable',
                'unit_command', 'command_target',
            ) if field in unit}
            for unit in raw.get(key, []) if isinstance(unit, dict)
        ]
    # Baseline's generic building projection omits cores; preserve owned identities
    # for authority summaries, reference checks and production views.
    state['buildings'] = [dict(b) for b in raw.get('buildings', []) if isinstance(b, dict)]
    # Enemy structure targets beyond the baseline's 180-row prompt cap remain visible.
    for row, enemy in zip(state.get('enemy_teams', []), raw.get('enemy_teams', [])):
        if not row.get('cores') and enemy.get('core'):
            row['core'] = {k: enemy['core'][k] for k in ('x', 'y', 'health', 'max_health', 'size') if k in enemy['core']}
            row['cores'] = [row['core']]
        row['building_table'] = table(enemy.get('buildings', []),
                                      ['block', 'x', 'y', 'health', 'max_health'])
    return state


def table(rows: list[dict], columns: list[str]) -> dict:
    return {'columns': columns, 'rows': [[row.get(key) for key in columns] for row in rows]}


def role_view(state: dict, role: str) -> dict:
    keys = COMMON | (PRODUCTION if role == 'production' else COMBAT)
    view = {key: state[key] for key in sorted(keys) if key in state}
    # Common API examples contain invented coordinates/IDs and every role's actions.
    # They describe syntax, not currently usable choices. The grounded execution
    # contract supplied by Roles provides the role-specific API syntax instead.
    if isinstance(view.get('action_contract'), dict):
        view['action_contract'] = {k: v for k, v in view['action_contract'].items() if k != 'shape'}
    if role == 'combat':
        view['unit_catalog'] = state.get('offensive_production', {}).get('unit_catalog', {})
        view['pending_training'] = state.get('rts_training_queues', [])
        view['pending_upgrades'] = state.get('rts_upgrade_queues', [])
        for key in ('friendly_units', 'enemy_units'):
            view[key] = table(state.get(key, []), [
                'id', 'type', 'team', 'x', 'y', 'health', 'max_health', 'commandable',
                'unit_command', 'command_target',
            ])
    else:
        view['opponent_summary'] = state.get('rts_operational_summary', {}).get('opponent_force_now', {})
    view['view_contract'] = {
        'role': role, 'omitted_top_level_fields': sorted(set(state) - keys),
        'facts_are_current': True, 'tables_are_lossless_for_included_rows': True,
        'missing_is_unknown': True,
    }
    return view


def commander_view(state: dict, proposals: list[dict], conflicts: list[dict], board: dict) -> dict:
    return {
        'episode_id': state['episode_id'], 'tick': state['tick'],
        'objective': state.get('pvp_objective'),
        'operational_summary': state.get('rts_operational_summary'),
        'control_points': state.get('rts_control_points'),
        'proposals': proposals, 'conflicts': conflicts, 'scratchpad': board,
    }


def json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
