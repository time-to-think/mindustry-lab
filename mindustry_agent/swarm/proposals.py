from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import json
from typing import Any

from ..policy import validate_decision
from .contracts import ActionContractError
from .limits import MAX_TECHNICAL_TTL_TICKS

ROLE_ACTIONS = {
    'production': {'place', 'remove', 'train_units', 'upgrade_units', 'resupply_turrets'},
    'combat': {'command_units', 'command_core_unit'},
}


def number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('Expected a finite number')
    return float(value)


def text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1000:
        raise ValueError('Expected nonempty text of at most 1000 characters')
    return value


@dataclass(frozen=True)
class Proposal:
    role: str
    proposal_id: str
    observed_tick: float
    expires_tick: float
    goal: str
    evidence: list[str]
    required_resources: dict[str, float]
    required_unit_ids: list[int]
    actions: list[dict]
    preconditions: list[dict]
    depends_on: list[str]
    exclusive_keys: list[str]
    command_intents: list[dict] = field(default_factory=list)

    def record(self) -> dict:
        return asdict(self)

    @classmethod
    def parse(cls, raw: dict, role: str, tick: float) -> 'Proposal':
        if not isinstance(raw, dict) or raw.get('role') != role:
            raise ActionContractError('Proposal role mismatch')
        observed, expires = number(raw['observed_tick']), number(raw['expires_tick'])
        if observed != tick or not observed <= expires <= observed + MAX_TECHNICAL_TTL_TICKS:
            raise ValueError(f'Proposal must reference this observation and expire within {MAX_TECHNICAL_TTL_TICKS} ticks')
        resources = raw['required_resources']
        if not isinstance(resources, dict):
            raise ValueError('required_resources must be an object')
        resources = {text(k): number(v) for k, v in resources.items()}
        if any(v < 0 for v in resources.values()):
            raise ValueError('Negative resource reservation')
        units = raw['required_unit_ids']
        if not isinstance(units, list) or any(type(v) is not int for v in units):
            raise ValueError('required_unit_ids must be integer IDs')
        conditions = raw['preconditions']
        if not isinstance(conditions, list) or len(conditions) > 20:
            raise ValueError('At most 20 preconditions')
        for condition in conditions:
            if (not isinstance(condition, dict) or condition.get('op') not in {'eq', 'gte', 'lte', 'exists'}
                    or not isinstance(condition.get('path'), list) or not condition['path']
                    or any(type(key) not in {str, int} for key in condition['path'])):
                raise ValueError('Invalid precondition')
            if condition['op'] != 'exists' and 'value' not in condition:
                raise ValueError('Precondition requires value')
        # Conditions are a conjunction; repeated identical clauses add no safety.
        conditions = list({json.dumps(c, sort_keys=True, ensure_ascii=False): c for c in conditions}.values())
        raw_actions = raw.get('actions')
        if isinstance(raw_actions, list):
            for action in raw_actions:
                if isinstance(action, dict) and action.get('type') not in ROLE_ACTIONS[role]:
                    raise ActionContractError(f'Action outside {role} scope or unknown API type: '
                                              f'{action.get("type")!r}; allowed={sorted(ROLE_ACTIONS[role])}')
        try:
            actions = validate_decision({'actions': raw['actions']})['actions']
        except (ValueError, KeyError, TypeError) as error:
            raise ActionContractError(f'Invalid action API shape: {error}') from error
        if any(action['type'] not in ROLE_ACTIONS[role] for action in actions):
            raise ActionContractError(f'Action outside role scope; {role} permits only {sorted(ROLE_ACTIONS[role])}')
        lists = {}
        for key in ('evidence', 'depends_on', 'exclusive_keys'):
            value = raw[key]
            if not isinstance(value, list) or len(value) > 20:
                raise ValueError(f'Invalid {key}')
            lists[key] = [text(item) for item in value]
        if not lists['evidence']:
            raise ValueError('Observed evidence is required')
        intents = raw.get('command_intents', [])
        if not isinstance(intents, list) or len(intents) > len(actions):
            raise ValueError('Invalid command_intents length/type')
        indexes = set()
        for intent in intents:
            if (not isinstance(intent, dict) or type(intent.get('action_index')) is not int
                    or not 0 <= intent['action_index'] < len(actions)
                    or intent['action_index'] in indexes
                    or intent.get('target_kind') not in {'semantic', 'tactical'}):
                raise ValueError('Invalid or duplicate command_intent action index/kind')
            indexes.add(intent['action_index'])
            for key in ('target_id', 'purpose', 'route_id', 'feasibility_rationale'):
                text(intent.get(key))
        return cls(role, text(raw['proposal_id']), observed, expires, text(raw['goal']),
                   lists['evidence'], resources, units, actions, conditions,
                   lists['depends_on'], lists['exclusive_keys'], intents)


def conditions_hold(proposal: Proposal, state: dict) -> bool:
    for condition in proposal.preconditions:
        value: Any = state
        try:
            for key in condition['path']:
                value = value[key]
            op = condition['op']
            expected = condition.get('value')
            if op == 'eq' and value != expected:
                return False
            if op == 'gte' and number(value) < number(expected):
                return False
            if op == 'lte' and number(value) > number(expected):
                return False
            if op == 'exists' and value is None:
                return False
        except (KeyError, IndexError, TypeError, ValueError):
            return False
    return True
