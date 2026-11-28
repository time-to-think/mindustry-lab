"""Optional local JSON output grammar, not a game-action legality validator."""
from __future__ import annotations

from copy import deepcopy

from ..action_contract import MAX_ACTIONS, action_shapes
from ..policy import TARGETED_UNIT_MODES
from .contracts import block_catalog, eligible_units, facilities, placement_choices, rows
from .proposals import ROLE_ACTIONS

CONTRACT_VERSION = 'role-actions-v6-targets'
from .limits import PROPOSAL_TTL_TICKS


def object_schema(properties: dict) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def array(items: dict, maximum: int = 20) -> dict:
    return {'type': 'array', 'items': items, 'maxItems': maximum}


def condition_options(state: dict) -> list[dict]:
    """Offer exact scalar facts; asset/unit checks remain in shared preflight."""
    options = []
    # Inventory totals are not per-proposal requirements. Resource checks are
    # compiled from action costs; do not suggest copying the entire stockpile.
    for key in ('active', 'id', 'task'):
        if key in (state.get('core_defender') or {}):
            options.append({'path': ['core_defender', key], 'op': 'eq', 'value': state['core_defender'][key]})
    return options


def role_schema(role: str, state: dict, board, *, candidate_review: bool = False) -> tuple[dict, dict]:
    string = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
    tick = state['tick']
    expiries = [tick + PROPOSAL_TTL_TICKS]
    conditions = condition_options(state)
    action_branches = observed_action_shapes(role, state)
    from .targets import target_catalog, PURPOSES, route_ids
    semantic_targets = list(target_catalog(state))
    for branch in list(action_branches):
        if branch['properties']['type']['const'] == 'command_units' and 'target_x' in branch['required'] and semantic_targets:
            semantic = deepcopy(branch)
            for key in ('target_x', 'target_y', 'target_unit_id'):
                semantic['properties'].pop(key, None)
                if key in semantic['required']:
                    semantic['required'].remove(key)
            action_branches.append(semantic)
    if candidate_review and role == 'combat':
        diagnostic = [b for b in action_branches if b['properties']['type']['const'] == 'command_units'
                      and b['properties']['mode']['const'] in TARGETED_UNIT_MODES
                      and 'target_x' not in b['properties']]
        if diagnostic:
            action_branches = diagnostic
    intent_common = {'action_index': {'type': 'integer', 'minimum': 0, 'maximum': MAX_ACTIONS-1},
                     'purpose': {'enum': PURPOSES}, 'route_id': {'enum': route_ids(state)},
                     'feasibility_rationale': string}
    intents = [object_schema({**intent_common, 'target_kind': {'const': 'tactical'},
                              'target_id': {'const': 'tactical_coordinate'}})]
    if semantic_targets:
        intents.append(object_schema({**intent_common, 'target_kind': {'const': 'semantic'},
                                      'target_id': {'enum': semantic_targets}}))
    available_types = sorted({branch['properties']['type']['const'] for branch in action_branches})
    proposal = object_schema({
        'role': {'const': role}, 'proposal_id': string, 'observed_tick': {'const': tick},
        'expires_tick': {'enum': expiries}, 'goal': string,
        'evidence': {**array(string), 'minItems': 1},
        'required_resources': object_schema({}),
        'required_unit_ids': array({'enum': [u['id'] for u in eligible_units(state)]}) if eligible_units(state)
                             else {'type': 'array', 'maxItems': 0},
        'actions': {**array({'anyOf': action_branches}, MAX_ACTIONS), 'minItems': 1} if action_branches else {'type': 'array', 'maxItems': 0},
        'preconditions': array({'enum': conditions}) if conditions else {'type': 'array', 'maxItems': 0},
        'depends_on': array({'enum': sorted(board.successful_ids)}) if board.successful_ids else {'type': 'array', 'maxItems': 0}, 'exclusive_keys': array(string),
        'command_intents': {**array({'anyOf': intents[-1:] if candidate_review and semantic_targets else intents}, MAX_ACTIONS),
                            **({'minItems': 1, 'maxItems': 1} if candidate_review and role == 'combat' and semantic_targets
                               and any(b['properties']['type']['const'] == 'command_units' for b in action_branches) else {})}
                           if role == 'combat' else {'type': 'array', 'maxItems': 0},
    })
    other = 'production' if role == 'combat' else 'combat'
    common = {'message_id': string, 'to_role': {'const': other}, 'expires_tick': {'enum': expiries},
              'goal': string, 'evidence': string}
    production = state.get('offensive_production') or {}
    producible = sorted({p['unit'] for f in production.get('factories', []) for p in f.get('plans', [])}
                        | {p['to_unit'] for f in production.get('reconstructors', []) for p in f.get('upgrades', [])})
    request = object_schema({**common, 'kind': {'const': 'request'},
                             'unit': {'enum': producible} if producible else string,
                             'count': {'type': 'integer', 'minimum': 1}, 'needed_by_tick': {'type': 'number'}})
    requests = [identifier for identifier, message in board.messages.items()
                if message['kind'] == 'request' and message.get('from_role') == 'combat'
                and message['to_role'] == 'production' and message['expires_tick'] >= tick]
    if role == 'combat':
        messages = array(request, 12) if producible else {'type': 'array', 'maxItems': 0}
    elif requests:
        reply = object_schema({**common, 'kind': {'const': 'reply'}, 'reply_to': {'enum': requests},
                               'feasible_count': {'type': 'integer', 'minimum': 0},
                               'estimated_ready_tick': {'type': ['number', 'null']}})
        messages = array(reply, 12)
    else:
        messages = {'type': 'array', 'maxItems': 0}
    from .authority import no_action_contract
    inaction, brief = no_action_contract(role, state, board)
    if candidate_review and available_types:
        inaction['properties']['code']['enum'] = ['acting']
    if candidate_review:
        proposal['properties']['actions']['maxItems'] = 1
    must_act = inaction['properties']['code']['enum'] == ['acting']
    schema = object_schema({'phase': string,
        'match_state': {'const': brief['match_state']}, 'no_action': inaction,
        'no_action_reason': {'const': ''} if must_act else {'type': 'string', 'maxLength': 1000},
        'proposals': {**array(proposal, (1 if candidate_review else 6) if action_branches else 0), **({'minItems': 1} if must_act else {})},
        'messages': messages})
    context = {'expiry_tick_choices': expiries, 'ttl_ticks': PROPOSAL_TTL_TICKS,
               'expiry_owner': 'runner; copy the single offered expiry, never select a shorter TTL', 'precondition_choices': conditions,
               'allowed_action_types': sorted(ROLE_ACTIONS[role]),
               'available_action_types': available_types,
               'action_shapes': [variant for kind in available_types for variant in action_shapes(kind)],
               'observed_choices': reference_choices(role, state),
               'reservation_policy': 'Return required_resources:{}; the compiler computes the exact exposed action costs. Never copy inventory or invent costs.',
               'new_squad_policy': 'Existing squad IDs reuse membership. A new squad name requires explicit observed living unit_ids (or a production rally assignment).',
               'semantic_targets': list(target_catalog(state).values()),
               'command_intent_policy': 'Every targeted command_units action needs one command_intent by action_index. Semantic: choose target_id, omit action target_x/y; compiler resolves them. Tactical: choose tactical_coordinate and supply actual API coordinates. Never use tactical coordinates for core destruction.',
               'no_action_contract': inaction, 'decision_brief': brief,
               'meaning': 'Choose zero or more offered conditions; other asset checks are automatic. '
                          'Use [] for no extra condition. Expiry is technical freshness, not strategy.'}
    return schema, context


def reference_choices(role: str, state: dict) -> dict:
    """Compact references for correction; initial prompts already have role views."""
    if role == 'production':
        return {
            'factories': facilities(state), 'reconstructors': facilities(state, upgrades=True),
            'construction_catalog': block_catalog(state), 'placement_anchors': placement_choices(state),
            'owned_buildings': [{k: b.get(k) for k in ('block', 'x', 'y')} for b in state.get('buildings', [])],
        }
    return {
        'living_units': [{k: u[k] for k in ('id', 'type')} for u in eligible_units(state)],
        'squads': [{k: s.get(k) for k in ('squad_id', 'member_ids', 'member_count', 'pending_training_units')}
                   for s in state.get('rts_squads', [])],
        'enemy_units': [{k: u.get(k) for k in ('id', 'x', 'y')} for u in state.get('enemy_units', [])],
        'core_defender': state.get('core_defender'),
    }


def observed_action_shapes(role: str, state: dict) -> list[dict]:
    """Specialize common API syntax by observed options, never rank strategies."""
    if role not in ROLE_ACTIONS:
        raise ValueError(f'Unknown role: {role}')
    result = []
    inventory = state.get('core', {}).get('items', {})
    catalog = block_catalog(state)
    placements = placement_choices(state)
    living = eligible_units(state)
    live_ids = sorted(u['id'] for u in living)
    live_types = sorted({u['type'] for u in living})
    squads = [s for s in state.get('rts_squads', [])
              if s.get('member_count', 0) > 0 or s.get('pending_training_units', 0) > 0]
    enemies = sorted(u['id'] for u in state.get('enemy_units', []))
    for kind in sorted(ROLE_ACTIONS[role]):
        for original in action_shapes(kind):
            if kind in {'train_units', 'upgrade_units'}:
                upgrade = kind == 'upgrade_units'
                for facility in facilities(state, upgrades=upgrade):
                    if not facility.get('available_for_new_order'):
                        continue
                    for plan in facility['choices']:
                        maximum = plan.get('maximum_startable_now_from_resources_and_units' if upgrade
                                           else 'maximum_trainable_from_current_stockpile', 0)
                        if maximum < 1:
                            continue
                        branch = deepcopy(original)
                        props = branch['properties']
                        if 'facility_id' in props:
                            props['facility_id'] = {'const': facility['facility_id']}
                        else:
                            props['x'], props['y'] = {'const': facility['x']}, {'const': facility['y']}
                        for key in (('from_unit', 'to_unit') if upgrade else ('unit',)):
                            props[key] = {'const': plan[key]}
                        props['count']['maximum'] = min(props['count']['maximum'], int(maximum))
                        result.append(branch)
            elif kind == 'place':
                for block, anchors in placements.items():
                    cost = catalog.get(block, {}).get('cost')
                    if cost is None or any(v > inventory.get(k, 0) for k, v in cost.items()):
                        continue
                    if 'placement_option_id' in original['properties']:
                        identifiers = sorted({a['placement_option_id'] for a in anchors if 'placement_option_id' in a})
                        if identifiers:
                            branch = deepcopy(original)
                            branch['properties'].update(block={'const': block}, placement_option_id={'enum': identifiers})
                            result.append(branch)
                    else:
                        for x, y in sorted({(a['x'], a['y']) for a in anchors}):
                            branch = deepcopy(original)
                            branch['properties'].update(block={'const': block}, x={'const': x}, y={'const': y})
                            result.append(branch)
            elif kind == 'remove':
                coordinates = {(b['x'], b['y']) for b in state.get('buildings', [])
                               if not str(b.get('block', '')).startswith('core-')}
                coordinates |= {(q['x'], q['y']) for q in state.get('rts_construction_queue', [])
                                if q.get('status') == 'queued'}
                for x, y in sorted(coordinates):
                    branch = deepcopy(original)
                    branch['properties'].update(x={'const': x}, y={'const': y})
                    result.append(branch)
            elif kind == 'command_units':
                base = deepcopy(original)
                if enemies:
                    if 'target_unit_id' in base['properties']:
                        base['properties']['target_unit_id'] = {'enum': enemies}
                else:
                    base['properties'].pop('target_unit_id', None)
                if live_ids:
                    base['properties']['unit_ids']['items'] = {'enum': live_ids}
                else:
                    base['properties']['unit_ids']['maxItems'] = 0
                if live_ids:
                    # No named squad: select living units by observed type/IDs.
                    unnamed = deepcopy(base)
                    unnamed['properties'].pop('squad_id')
                    unnamed['properties']['unit'] = {'enum': ['all', *live_types]}
                    result.append(unnamed)
                    # API permits creating a new squad, but never fictitious membership.
                    named = deepcopy(base)
                    named['properties']['unit'] = {'enum': ['all', *live_types]}
                    named['properties']['unit_ids']['minItems'] = 1
                    named['required'] += ['squad_id', 'unit_ids']
                    result.append(named)
                for squad in squads:
                    branch = deepcopy(base)
                    branch['properties']['squad_id'] = {'const': squad['squad_id']}
                    pending_types = {q.get('unit') for q in state.get('rts_training_queues', [])
                                     if q.get('squad_id') == squad['squad_id'] and q.get('unit')}
                    member_types = {u['type'] for u in living if u['id'] in squad.get('member_ids', [])}
                    branch['properties']['unit'] = {'enum': ['all', *sorted(member_types | pending_types)]}
                    branch['required'] += ['squad_id']
                    result.append(branch)
            elif kind == 'command_core_unit':
                defender = state.get('core_defender') or {}
                if not defender.get('active'):
                    continue
                branch = deepcopy(original)
                mode = branch['properties']['mode']['const']
                if mode == 'mine':
                    resources = defender.get('mineable_resources', [])
                    if not resources:
                        continue
                    branch['properties']['resource'] = {'enum': resources}
                if mode == 'supply':
                    resources = [r for r, v in inventory.items() if v > 0]
                    if not resources:
                        continue
                    branch['properties']['resource'] = {'enum': sorted(resources)}
                    source = (state.get('core', {}).get('x'), state.get('core', {}).get('y'))
                    destinations = {(b.get('x'), b.get('y')) for b in state.get('buildings', [])
                                    if isinstance(b.get('x'), int) and isinstance(b.get('y'), int)}
                    destinations.discard(source)
                    for x, y in sorted(destinations):
                        supplied = deepcopy(branch)
                        supplied['properties'].update(target_x={'const': x}, target_y={'const': y})
                        result.append(supplied)
                    continue
                result.append(branch)
            elif kind == 'resupply_turrets':
                defense = state.get('rts_defense') or {}
                owned = {b.get('block') for b in defense.get('existing_structures', [])}
                table = defense.get('structure_catalog') or {}
                ammo_index = table.get('ammo_columns', []).index('resource') if 'resource' in table.get('ammo_columns', []) else None
                resources = set()
                for block in rows(table, 'structure_columns'):
                    if block.get('name') in owned and ammo_index is not None:
                        resources.update(a[ammo_index] for a in block.get('ammo', []) if len(a) > ammo_index)
                for resource in sorted(resources):
                    maximum = min(original['properties']['max_items']['maximum'], int(inventory.get(resource, 0)))
                    if maximum < 1:
                        continue
                    branch = deepcopy(original)
                    branch['properties']['ammo'] = {'const': resource}
                    branch['properties']['max_items']['maximum'] = maximum
                    result.append(branch)
    expanded = []
    for branch in result:
        if branch['properties']['type']['const'] == 'command_units':
            for unit_type in branch['properties']['unit']['enum']:
                typed = deepcopy(branch)
                typed['properties']['unit'] = {'const': unit_type}
                ids = [u['id'] for u in living if unit_type in {'all', u['type']}]
                selection = typed['properties']['unit_ids']
                if ids:
                    selection['items'] = {'enum': sorted(ids)}
                elif selection.get('minItems', 0) > 0:
                    continue
                else:
                    selection['maxItems'] = 0
                expanded.append(typed)
        else:
            expanded.append(branch)
    for branch in expanded:
        for key, spec in branch['properties'].items():
            axis = 'width' if key.endswith('_x') or key == 'x' else 'height' if key.endswith('_y') or key == 'y' else None
            limit = (state.get('map') or {}).get(axis) if axis else None
            if spec.get('type') == 'integer' and type(limit) is int and limit > 0:
                spec.update(minimum=0, maximum=limit - 1)
    return expanded
