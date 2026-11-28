"""Compile model-selected semantic goals to the existing coordinate action API."""
from copy import deepcopy
import math
import re

from ..policy import TARGETED_UNIT_MODES
from .contracts import ActionContractError, eligible_units, rows

PURPOSES = ['recon', 'harass', 'capture', 'core_destroy', 'defend', 'rally', 'retreat', 'maneuver']


def target_catalog(state):
    targets = {}
    cores = []
    for enemy in (state.get('enemy_teams') or []):
        team = enemy.get('team')
        team = team.get('name') if isinstance(team, dict) else team
        seen = set()
        for core in enemy.get('cores') or [enemy.get('core') or {}]:
            xy = (core.get('x'), core.get('y'))
            if xy in seen or not all(type(v) is int for v in xy) or core.get('health', 1) <= 0:
                continue
            seen.add(xy)
            cores.append({'kind': 'enemy_core', 'x': xy[0], 'y': xy[1], 'team': team,
                          'health': core.get('health'), 'identity': [team, *xy]})
    for core in cores:
        key = 'enemy_core' if len(cores) == 1 else f'enemy_core:{core["team"]}:{core["x"]}:{core["y"]}'
        targets[key] = {'target_id': key, **core}
    for point in (state.get('rts_control_points') or []):
        if not all(type(point.get(k)) is int for k in ('x', 'y')):
            continue
        key = str(point['id'])
        if key in targets:
            key = 'control_point:' + key
        targets[key] = {'target_id': key, 'kind': 'control_point', 'x': point['x'], 'y': point['y'],
                        'owner': point.get('owner'), 'identity': [point['id'], point.get('owner')],
                        'capture_radius_tiles': point.get('capture_radius_tiles')}
    # Rally coordinates are offered only when explicitly observed, never invented.
    for squad in (state.get('rts_squads') or []):
        rally = squad.get('rally_position') or squad.get('rally') or {}
        if isinstance(rally, dict) and all(type(rally.get(k)) is int for k in ('x', 'y')):
            key = 'rally:' + str(squad['squad_id'])
            targets[key] = {'target_id': key, 'kind': 'rally_position', 'x': rally['x'], 'y': rally['y'],
                            'identity': [squad['squad_id'], rally['x'], rally['y']]}
    return targets


def signature(target):
    return {k: target.get(k) for k in ('target_id', 'kind', 'identity', 'x', 'y')}


def route_ids(state):
    return ['unknown', *[r['id'] for r in ((state.get('rts_battlefield') or {}).get('lanes') or []) if 'id' in r]]


def selected_observed_units(action, state):
    living = eligible_units(state)
    if action.get('unit_ids'):
        return [u for u in living if u['id'] in action['unit_ids']]
    squad = next((s for s in (state.get('rts_squads') or []) if s['squad_id'] == action.get('squad_id')), None)
    return [u for u in living if (not squad or u['id'] in squad.get('member_ids', []))
            and action.get('unit') in {'all', u['type']}]


def claims_core_attack(raw):
    text = ' '.join([raw.get('goal', ''), *raw.get('evidence', [])])
    return bool(re.search(r'\b(?:attack|destroy|strike|assault)\b.{0,70}\benemy core\b|'
                          r'적\s*코어.{0,20}(?:공격|파괴)', text, re.I))


def compile_targets(raw, state, *, require_bindings=False):
    """Never chooses a target. Adds coordinates only for an explicit semantic ID."""
    raw = deepcopy(raw)
    bindings = raw.get('command_intents', [])
    if not isinstance(bindings, list):
        raise ActionContractError('command_intents must be an array')
    catalog = target_catalog(state)
    used = set()
    for intent in bindings:
        if not isinstance(intent, dict) or type(intent.get('action_index')) is not int:
            raise ActionContractError('Invalid command intent/action index')
        index = intent['action_index']
        if index in used or not 0 <= index < len(raw.get('actions', [])):
            raise ActionContractError('Duplicate or out-of-range command intent')
        used.add(index)
        action = raw['actions'][index]
        if action.get('type') != 'command_units' or action.get('mode') not in TARGETED_UNIT_MODES:
            raise ActionContractError('Command intent must bind a targeted command_units action')
        if intent.get('purpose') not in PURPOSES or not isinstance(intent.get('feasibility_rationale'), str) or not intent['feasibility_rationale'].strip():
            raise ActionContractError('Command intent needs an attack purpose and feasibility rationale')
        if intent.get('route_id') not in route_ids(state):
            raise ActionContractError('Route must reference an observed lane or unknown; never invent a path')
        if intent.get('target_kind') == 'semantic':
            target = catalog.get(intent.get('target_id'))
            if not target:
                raise ActionContractError('Semantic target ID is not observed')
            if intent['purpose'] == 'core_destroy' and target['kind'] != 'enemy_core':
                raise ActionContractError('Core destruction must reference an observed enemy core')
            for axis in ('x', 'y'):
                if 'target_' + axis in action and action['target_' + axis] != target[axis]:
                    raise ActionContractError('goal_action_target_mismatch: coordinates disagree with selected semantic target')
                action['target_' + axis] = target[axis]
            if action.get('target_unit_id') is not None:
                raise ActionContractError('A semantic structure/point target cannot also target a different unit')
            label = r'(?:enemy core|적\s*코어)' if target['kind'] == 'enemy_core' else re.escape(target['target_id'])
            for description in [raw.get('goal', ''), *raw.get('evidence', [])]:
                for match in re.finditer(label + r'.{0,40}?\(?\s*(-?\d+)\s*,\s*(-?\d+)\s*\)?', description, re.I):
                    if tuple(map(int, match.groups())) != (target['x'], target['y']):
                        raise ActionContractError('goal_evidence_target_mismatch: named goal coordinates contradict the observed target')
            intent['resolved_target'] = signature(target)
        elif intent.get('target_kind') == 'tactical' and intent.get('target_id') == 'tactical_coordinate':
            if intent['purpose'] == 'core_destroy' or claims_core_attack(raw):
                raise ActionContractError('An enemy-core attack must select a semantic target ID, not tactical coordinates')
            if not all(type(action.get('target_' + k)) is int for k in ('x', 'y')):
                raise ActionContractError('Tactical coordinate intent requires actual integer action coordinates')
        else:
            raise ActionContractError('Unknown semantic/tactical target kind')
        if claims_core_attack(raw) and intent.get('resolved_target', {}).get('kind') != 'enemy_core':
            raise ActionContractError('goal_action_target_mismatch: core attack goal must reference an enemy core')
    required = set(raw.get('required_unit_ids', []))
    for index, action in enumerate(raw.get('actions', [])):
        if action.get('type') != 'command_units':
            continue
        required.update(u['id'] for u in selected_observed_units(action, state))
        if action.get('mode') in TARGETED_UNIT_MODES and index not in used:
            if require_bindings:
                raise ActionContractError('Every targeted command_units action requires command_intents; choose a semantic ID or explicit tactical kind')
            # Legacy plain JSON is checked too: never silently fix a bad coordinate.
            if claims_core_attack(raw):
                raise ActionContractError('goal_action_target_mismatch: select a semantic enemy-core ID in command_intents')
            if 'target_x' not in action or 'target_y' not in action:
                raise ActionContractError('Missing semantic binding or tactical coordinates')
    raw['required_unit_ids'] = sorted(required)
    raw['command_intents'] = bindings
    return raw


def validate_targets(proposal, state):
    for index, action in enumerate(proposal.actions):
        if action.get('type') == 'command_units' and claims_core_attack(proposal.record()):
            if not any(i.get('action_index') == index and i.get('target_kind') == 'semantic'
                       and i.get('resolved_target', {}).get('kind') == 'enemy_core' for i in proposal.command_intents):
                raise ActionContractError('goal_action_target_mismatch: enemy-core goal needs a semantic binding')
    catalog = target_catalog(state)
    for intent in proposal.command_intents:
        index = intent['action_index']
        action = proposal.actions[index]
        if intent['target_kind'] != 'semantic':
            continue
        target = catalog.get(intent['target_id'])
        expected = intent.get('resolved_target')
        if not target or expected != signature(target):
            raise ActionContractError('semantic_target_changed_or_missing')
        if (action.get('target_x'), action.get('target_y')) != (target['x'], target['y']):
            raise ActionContractError('goal_action_target_mismatch')


def combat_context(state):
    return {'targets': list(target_catalog(state).values()),
            'routes': ((state.get('rts_battlefield') or {}).get('lanes') or []),
            'path_evidence': 'Observed lane geometry only; no engine path or travel time is known.',
            'friendly_force': eligible_units(state),
            'unit_capabilities': [r for r in rows((state.get('offensive_production') or {}).get('unit_catalog') or {}, 'stat_columns')
                                  if r.get('unit') in {u['type'] for u in eligible_units(state)}],
            'enemy_units': state.get('enemy_units', []),
            'enemy_structures': [{'team': e.get('team'), 'structures': e.get('building_table')} for e in (state.get('enemy_teams') or [])]}


def assessment_records(proposal, state):
    stats = {u.get('unit'): u for u in rows((state.get('offensive_production') or {}).get('unit_catalog') or {}, 'stat_columns')}
    assessments = []
    for intent in proposal.command_intents:
        action = proposal.actions[intent['action_index']]
        units = selected_observed_units(action, state)
        # The actual implicit engine selection may be smaller than conservative locks.
        selected_ids = action.get('unit_ids') or [u['id'] for u in units]
        target_xy = (action['target_x'], action['target_y'])
        assessments.append({'proposal_id': proposal.proposal_id, 'intent': intent,
            'observed_eligible_unit_ids': selected_ids, 'eligible_count': len(units),
            'requested_max_units': action.get('max_units'),
            'selection_note': 'Implicit selectors are conservative eligibility, not proof of exact engine-selected members.',
            'force': [{**u, 'capabilities': stats.get(u['type'])} for u in units],
            'distance_lower_bounds_tiles': {str(u['id']): math.hypot(u['x']-target_xy[0], u['y']-target_xy[1])
                                          for u in units if all(type(u.get(k)) in {int, float} and math.isfinite(u[k]) for k in ('x', 'y'))},
            'route_execution': 'Analytical lane hypothesis only; this coordinate API does not enforce route waypoints.',
            'route': next((r for r in ((state.get('rts_battlefield') or {}).get('lanes') or []) if r.get('id') == intent['route_id']), None),
            'enemy_units': state.get('enemy_units', []),
            'enemy_structures': [{'team': e.get('team'), 'structures': e.get('building_table')} for e in (state.get('enemy_teams') or [])],
            'limits': 'Straight-line distance is not a computed path; feasibility is the model rationale, not a verified strategy score.'})
    return assessments
