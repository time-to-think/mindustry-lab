"""Canonical JSON output shapes accepted by policy.validate_decision.

This describes strict, typed model output, a subset of the baseline's deliberately
lenient number coercion/default handling. Game legality stays in policy/Java.
Tests check every branch, optional field and boundary against the shared validator.
"""
from __future__ import annotations

from copy import deepcopy

from .policy import CORE_UNIT_COMMAND_MODES, MAX_ACTIONS, TARGETED_UNIT_MODES, UNIT_COMMAND_MODES

STRING = {'type': 'string', 'minLength': 1}
INTEGER = {'type': 'integer'}
SQUAD_NAME = {**STRING, 'pattern': '^[A-Za-z0-9_-]{1,40}$'}


def integer(minimum: int, maximum: int) -> dict:
    return {'type': 'integer', 'minimum': minimum, 'maximum': maximum}


def shape(kind: str, fields: dict, required=()) -> dict:
    return {'type': 'object', 'properties': {'type': {'const': kind}, **deepcopy(fields)},
            'required': ['type', *required], 'additionalProperties': False}


def action_shapes(kind: str) -> list[dict]:
    """Actual API fields only. Alternatives preserve coordinate/reference forms."""
    xy = {'x': INTEGER, 'y': INTEGER}
    if kind == 'place':
        base = {'block': STRING, 'rotation': integer(0, 3)}
        return [shape(kind, {**base, **xy}, ('block', 'x', 'y')),
                shape(kind, {**base, 'placement_option_id': STRING}, ('block', 'placement_option_id'))]
    if kind == 'remove':
        return [shape(kind, xy, ('x', 'y'))]
    if kind in {'train_units', 'upgrade_units'}:
        fields = {'count': integer(1, 50)}
        required = ['count']
        if kind == 'train_units':
            fields['unit'] = STRING
            required += ['unit']
        else:
            fields.update(from_unit=STRING, to_unit=STRING)
            required += ['from_unit', 'to_unit']
        variants = []
        for location, location_required in ((xy, ['x', 'y']), ({'facility_id': STRING}, ['facility_id'])):
            variants.append(shape(kind, {**fields, **location}, required + location_required))
            if kind == 'train_units':
                rally = {'rally_x': INTEGER, 'rally_y': INTEGER, 'rally_radius': integer(2, 12)}
                variants.append(shape(kind, {**fields, **location, **rally},
                                      required + location_required + ['rally_x', 'rally_y']))
                variants.append(shape(kind, {**fields, **location, **rally, 'squad_id': SQUAD_NAME},
                                      required + location_required + ['rally_x', 'rally_y', 'squad_id']))
        return variants
    if kind == 'command_units':
        variants = []
        for mode in UNIT_COMMAND_MODES:
            fields = {'mode': {'const': mode}, 'unit': STRING, 'max_units': integer(1, 200),
                      'engagement_radius': integer(2, 40), 'squad_id': STRING,
                      'unit_ids': {'type': 'array', 'items': INTEGER, 'maxItems': 200, 'uniqueItems': True}}
            required = ['mode', 'unit']
            if mode in TARGETED_UNIT_MODES:
                fields.update(target_x=INTEGER, target_y=INTEGER, target_radius=integer(0, 30))
                required += ['target_x', 'target_y']
            if mode == 'attack':
                fields['target_unit_id'] = INTEGER
            variants.append(shape(kind, fields, required))
        return variants
    if kind == 'command_core_unit':
        variants = []
        for mode in CORE_UNIT_COMMAND_MODES:
            fields, required = {'mode': {'const': mode}}, ['mode']
            if mode in {'mine', 'supply'}:
                fields['resource'] = STRING
                required += ['resource']
            if mode == 'supply':
                fields.update(target_x=INTEGER, target_y=INTEGER)
                required += ['target_x', 'target_y']
            variants.append(shape(kind, fields, required))
        return variants
    if kind == 'resupply_turrets':
        fields = {'ammo': STRING, 'max_items': integer(1, 200), 'reserve_copper': integer(0, 1000),
                  'below_fraction': {'type': 'number', 'minimum': 0, 'maximum': 1}}
        return [shape(kind, fields, list(fields))]
    raise ValueError(f'No output schema for API action: {kind}')


def action_schema(kinds) -> dict:
    return {'anyOf': [variant for kind in sorted(kinds) for variant in action_shapes(kind)]}
