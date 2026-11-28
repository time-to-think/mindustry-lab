"""Observed asset/cost joins, not alternative game rules or strategy selection."""
from __future__ import annotations

from ..policy import DecisionError


class ActionContractError(DecisionError):
    """An invalid action/reference may receive at most one model correction."""


def rows(table: dict, key: str = 'columns') -> list[dict]:
    return [dict(zip(table.get(key, []), row)) for row in table.get('rows', [])]


def block_catalog(state: dict) -> dict[str, dict]:
    production = state.get('offensive_production') or {}
    blocks = {}
    for group, name in (('factories', 'factory'), ('reconstructors', 'reconstructor')):
        for entry in production.get(group, []):
            blocks[entry[name]] = {'cost': entry.get('construction_cost_from_core')}
    defense = (state.get('rts_defense') or {}).get('structure_catalog') or {}
    for entry in rows(defense, 'structure_columns'):
        blocks[entry['name']] = {'cost': entry.get('construction_cost'), 'ammo': entry.get('ammo', [])}
    return blocks


def facilities(state: dict, *, upgrades: bool = False) -> list[dict]:
    group = 'reconstructors' if upgrades else 'factories'
    choices = 'upgrades' if upgrades else 'plans'
    result = []
    for entry in (state.get('offensive_production') or {}).get(group, []):
        for instance in entry.get('existing_instances', []):
            result.append({**instance, 'choices': entry.get(choices, [])})
    return result


def eligible_units(state: dict) -> list[dict]:
    defender = (state.get('core_defender') or {}).get('id')
    return [u for u in state.get('friendly_units', []) if u.get('commandable')
            and u.get('id') != defender and u.get('health', 1) > 0]


def placement_choices(state: dict) -> dict[str, list[dict]]:
    """Decode production anchors and common policy's turret/wall anchor tables."""
    choices: dict[str, list[dict]] = {}
    for option in rows(state.get('rts_production_placement_options') or {}):
        for name in option.get('compatible_structures', []):
            choices.setdefault(name, []).append({key: option[key] for key in ('x', 'y', 'placement_option_id')})
    for approach in (state.get('rts_defense') or {}).get('approach_directions', []):
        for name, table in approach.get('valid_turret_placement_samples', {}).items():
            for anchor in rows(table):
                choices.setdefault(name, []).append({'x': anchor['x'], 'y': anchor['y']})
        for group in approach.get('valid_wall_placement_groups', []):
            for name in group.get('compatible_walls', []):
                for anchor in rows(group):
                    choices.setdefault(name, []).append({'x': anchor['x'], 'y': anchor['y']})
    return choices


def facility_plan(action: dict, state: dict) -> dict:
    upgrade = action['type'] == 'upgrade_units'
    for facility in facilities(state, upgrades=upgrade):
        by_id = action.get('facility_id') is not None
        matches = (action.get('facility_id') == facility.get('facility_id') if by_id else
                   (action.get('x'), action.get('y')) == (facility.get('x'), facility.get('y')))
        if not matches:
            continue
        for plan in facility['choices']:
            if ((not upgrade and plan.get('unit') == action.get('unit')) or
                (upgrade and (plan.get('from_unit'), plan.get('to_unit')) ==
                 (action.get('from_unit'), action.get('to_unit')))):
                return plan
        raise ActionContractError('Selected facility does not expose the requested unit/upgrade pair')
    raise ActionContractError('Facility ID/coordinates are not present in the observed state')


def validate_references(actions: list[dict], state: dict) -> None:
    living = {u['id']: u for u in eligible_units(state)}
    types = {u['type'] for u in living.values()}
    squads = {s['squad_id']: s for s in state.get('rts_squads', [])}
    enemies = {u['id'] for u in state.get('enemy_units', [])}
    blocks = block_catalog(state)
    options = placement_choices(state)
    for action in actions:
        kind = action['type']
        if kind in {'train_units', 'upgrade_units'}:
            facility_plan(action, state)
        elif kind == 'place':
            block = action['block']
            if block not in blocks:
                raise ActionContractError('Block is not present in the observed construction catalog')
            if action.get('placement_option_id') is not None:
                if not any(p.get('placement_option_id') == action['placement_option_id'] for p in options.get(block, [])):
                    raise ActionContractError('Placement option is not observed/compatible with this block')
            # Exact coordinates remain part of the existing API. Java checks actual
            # tile legality; offered anchors are grounded choices, not a build order.
        elif kind == 'command_units':
            if not set(action.get('unit_ids', [])) <= living.keys():
                raise ActionContractError('unit_ids must reference living commandable friendly units')
            if action['unit'] != 'all' and any(living[uid]['type'] != action['unit'] for uid in action.get('unit_ids', [])):
                raise ActionContractError('unit_ids do not match the selected observed unit type')
            squad = squads.get(action.get('squad_id'))
            if (action.get('squad_id') and squad is None and not action.get('unit_ids')
                    and not any(action['unit'] in {'all', u['type']} for u in living.values())):
                raise ActionContractError('Unknown squad ID has no observed living members for formation')
            if action['unit'] != 'all' and action['unit'] not in types:
                pending = {q.get('unit') for q in state.get('rts_training_queues', []) if q.get('status') == 'training'}
                if squad is None or action['unit'] not in pending:
                    raise ActionContractError('Unit type is not observed in living forces or this pending squad')
            if action.get('target_unit_id') is not None and action['target_unit_id'] not in enemies:
                raise ActionContractError('Target unit ID is not in the current enemy observation')
        elif kind == 'remove':
            owned = list(state.get('buildings', [])) + list(state.get('rts_construction_queue', []))
            if not any((b.get('x'), b.get('y')) == (action['x'], action['y']) for b in owned):
                raise ActionContractError('Removal coordinates are not observed friendly buildings/queues')
        elif kind == 'command_core_unit' and action['mode'] == 'supply':
            target = (action['target_x'], action['target_y'])
            source = ((state.get('core') or {}).get('x'), (state.get('core') or {}).get('y'))
            if target == source or not any((b.get('x'), b.get('y')) == target for b in state.get('buildings', [])):
                raise ActionContractError('Supply destination must be an observed owned destination building, not the source core')


def reservation_costs(actions: list[dict], state: dict) -> dict[str, float]:
    """Server-exposed costs only; resupply's max_items is an explicit upper budget."""
    total: dict[str, float] = {}
    for action in actions:
        kind = action['type']
        if kind == 'place':
            cost = block_catalog(state).get(action['block'], {}).get('cost')
        elif kind in {'train_units', 'upgrade_units'}:
            plan = facility_plan(action, state)
            per_unit = plan.get('item_cost_per_unit')
            cost = None if per_unit is None else {k: v * action['count'] for k, v in per_unit.items()}
        elif kind == 'resupply_turrets':
            cost = {action['ammo']: action['max_items']}
        else:
            cost = {}
        if cost is None:
            raise ActionContractError('Authoritative action cost is unavailable; re-observe rather than invent it')
        for item, amount in cost.items():
            total[item] = total.get(item, 0) + amount
    return {k: v for k, v in total.items() if v > 0}
