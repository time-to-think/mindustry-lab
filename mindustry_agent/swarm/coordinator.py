from __future__ import annotations

from dataclasses import dataclass, field
import json
import time

from ..llm import OpenAICompatibleLlm
from ..policy import MAX_ACTIONS, validate_decision
from ..runner import preflight_rts_queue_actions
from .memory import Scratchpad
from .proposals import Proposal, conditions_hold
from .views import commander_view, json_bytes
from .contracts import validate_references
from .targets import validate_targets


@dataclass
class Candidate:
    proposal: Proposal
    actions: list[dict]
    resources: dict[str, float] = field(default_factory=dict)
    claims: set[str] = field(default_factory=set)
    units: set[int] = field(default_factory=set)


def _claims(proposal: Proposal, actions: list[dict], raw: dict) -> Candidate:
    """Reserve common assets, using authoritative exposed costs, never choosing tactics.

    Geometry here is a conservative lock only; Java remains the placement authority.
    Implicit unit selection locks every eligible unit, avoiding guessed memberships.
    """
    candidate = Candidate(proposal, actions, {},
                          set(proposal.exclusive_keys), set(proposal.required_unit_ids))
    definitions = {b['name']: b for b in raw.get('available_blocks', [])}
    buildings = {(b.get('x'), b.get('y')): b for b in raw.get('buildings', [])}
    units = {u['id']: u for u in raw.get('friendly_units', []) if u.get('commandable') and u.get('health', 1) > 0}
    defender_id = (raw.get('core_defender') or {}).get('id')
    units.pop(defender_id, None)
    squads = {s['squad_id']: s for s in raw.get('rts_squads', [])}
    derived: dict[str, float] = {}
    signatures = set()
    local_claims = set()
    for action in actions:
        signature = json.dumps(action, sort_keys=True)
        if signature in signatures:
            raise ValueError('duplicate_action_in_proposal')
        signatures.add(signature)
        kind = action['type']
        coordinate = (action.get('x'), action.get('y'))
        cost = {}
        claims = set()
        selected = set()
        if kind == 'place':
            definition = definitions.get(action['block'])
            if definition is None or 'cost' not in definition:
                raise ValueError('construction_cost_not_observed')
            cost = definition.get('cost', {})
            size = int(definition.get('size', 1))
            offset = (size - 1) // 2
            claims |= {f'tile:{coordinate[0] - offset + dx}:{coordinate[1] - offset + dy}'
                       for dx in range(size) for dy in range(size)}
            if any(coordinate == (q.get('x'), q.get('y')) for q in raw.get('rts_construction_queue', [])
                   if q.get('status') == 'queued'):
                raise ValueError('construction_already_queued')
        elif kind in {'train_units', 'upgrade_units'}:
            claims.add(f'facility:{coordinate}')
            building = buildings.get(coordinate, {})
            definition = definitions.get(building.get('block'), {})
            options = definition.get('unit_plans' if kind == 'train_units' else 'unit_upgrades', [])
            plan = next((p for p in options if
                         (p.get('unit') == action.get('unit') if kind == 'train_units' else
                          (p.get('from_unit'), p.get('to_unit')) ==
                          (action.get('from_unit'), action.get('to_unit')))), None)
            if plan is None or 'item_cost' not in plan:
                raise ValueError('production_cost_not_observed')
            cost = {k: v * action['count'] for k, v in plan['item_cost'].items()}
            if kind == 'upgrade_units':
                # Java selects input units. Lock all potentially selected matching units.
                selected = {uid for uid, unit in units.items() if unit['type'] == action['from_unit']}
        elif kind == 'command_units':
            squad = squads.get(action.get('squad_id'))
            if action.get('squad_id'):
                claims.add('squad:' + action['squad_id'])
            if action.get('unit_ids'):
                selected = set(action['unit_ids'])
            elif squad is not None:
                selected = set(squad.get('member_ids', []))
            else:
                selected = {uid for uid, unit in units.items()
                            if action['unit'] == 'all' or unit['type'] == action['unit']}
        elif kind == 'command_core_unit':
            claims.add('core_unit')
        elif kind == 'remove':
            claims.add(f'tile:{coordinate[0]}:{coordinate[1]}')
            claims.add(f'facility:{coordinate}')
        elif kind == 'resupply_turrets':
            cost = {action['ammo']: action['max_items']}
            claims.add('turret_resupply')
        claims |= {f'unit:{uid}' for uid in selected}
        if claims & local_claims:
            raise ValueError('overlapping_actions_within_proposal')
        local_claims |= claims
        candidate.units |= selected
        for item, amount in cost.items():
            derived[item] = derived.get(item, 0) + amount
    candidate.claims |= local_claims | {f'unit:{uid}' for uid in candidate.units}
    # Separate proposals that enqueue construction require a strategic queue ordering.
    if any(a['type'] == 'place' for a in actions):
        candidate.claims.add('construction_queue_order')
    for item, amount in derived.items():
        candidate.resources[item] = amount
    return candidate


def prepare(proposals: list[Proposal], raw: dict, state: dict, board: Scratchpad) -> tuple[list[Candidate], list[dict]]:
    candidates, rejected = [], []
    for proposal in proposals:
        reason = None
        if proposal.proposal_id in board.submitted_ids:
            reason = 'proposal_already_submitted'
        elif not proposal.observed_tick <= state['tick'] <= proposal.expires_tick:
            reason = 'proposal_expired_or_future'
        elif not conditions_hold(proposal, state):
            reason = 'precondition_failed'
        elif any(dep not in board.successful_ids for dep in proposal.depends_on):
            reason = 'dependency_not_successful_in_prior_submission'
        if reason:
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': reason})
            continue
        try:
            validate_targets(proposal, state)
        except ValueError as error:
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': str(error)})
            continue
        actions, skips = preflight_rts_queue_actions(state, proposal.actions)
        if skips:
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': 'common_preflight', 'skips': skips})
            continue
        try:
            validate_references(actions, state)
            candidate = _claims(proposal, actions, raw)
        except ValueError as error:
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': str(error)})
            continue
        if any(board.asset_locks.get(claim, -1) >= state['tick'] for claim in candidate.claims):
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': 'emergency_asset_reserved'})
            continue
        inventory = state.get('core', {}).get('items', {})
        living = {u['id'] for u in raw.get('friendly_units', []) if u.get('health', 1) > 0}
        if not candidate.units <= living:
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': 'required_unit_missing'})
        elif any(amount > inventory.get(item, 0) for item, amount in candidate.resources.items()):
            rejected.append({'proposal_id': proposal.proposal_id, 'reason': 'insufficient_shared_resources'})
        else:
            candidates.append(candidate)
    return candidates, rejected


def conflicts(candidates: list[Candidate], state: dict) -> list[dict]:
    found = []
    for index, left in enumerate(candidates):
        for right in candidates[index + 1:]:
            shared = left.claims & right.claims
            if shared:
                found.append({'proposal_ids': [left.proposal.proposal_id, right.proposal.proposal_id],
                              'reason': 'exclusive_assets_or_strategy', 'claims': sorted(shared)})
    inventory = state.get('core', {}).get('items', {})
    totals = {}
    for candidate in candidates:
        for item, amount in candidate.resources.items():
            totals[item] = totals.get(item, 0) + amount
    for item, total in totals.items():
        if total > inventory.get(item, 0):
            found.append({'proposal_ids': [c.proposal.proposal_id for c in candidates
                                           if c.resources.get(item, 0) > 0],
                          'reason': 'shared_resource_budget', 'item': item})
    count = sum(len(c.actions) for c in candidates)
    limit = state.get('action_contract', {}).get('max_actions') or MAX_ACTIONS
    if count > min(limit, MAX_ACTIONS):
        found.append({'proposal_ids': [c.proposal.proposal_id for c in candidates],
                      'reason': 'shared_action_budget'})
    return found


class Coordinator:
    def __init__(self, llm: OpenAICompatibleLlm):
        self.llm = llm
        self.metrics: list[dict] = []
        self.last_conflicts: list[dict] = []
        self.last_decision: dict = {'commander_called': False, 'reasons': []}

    def choose(self, candidates: list[Candidate], state: dict, board: Scratchpad,
               phase_changed: bool) -> list[Proposal]:
        collision = conflicts(candidates, state)
        for reply in board.messages.values():
            if reply['kind'] != 'reply' or reply['expires_tick'] < state['tick']:
                continue
            request = board.messages.get(reply['reply_to'])
            if not request or request['expires_tick'] < state['tick']:
                continue
            if (reply['feasible_count'] < request['count']
                    or reply['estimated_ready_tick'] is None
                    or reply['estimated_ready_tick'] > request['needed_by_tick']):
                if reply['message_id'] not in board.arbitrated_replies:
                    collision.append({'reason': 'request_capacity_or_timing_conflict',
                                      'request': request, 'reply': reply})
        self.last_conflicts = collision
        self.last_decision = {'commander_called': bool(collision),
                              'reasons': [c['reason'] for c in collision],
                              'phase_change_only_ignored': bool(phase_changed and not collision)}
        if not collision:
            return [c.proposal for c in candidates]
        context = commander_view(state, [c.proposal.record() for c in candidates], collision, board.snapshot())
        prompt = (
            'You coordinate role proposals; do not author game actions. Return JSON '
            '{"selected_ids":[proposal IDs],"directive":string}. Choose a conflict-free subset '
            '(empty is allowed), and give a short revised objective/timing for the roles next turn. '
            'Only arbitrate current evidence, feasibility replies and actual resource/asset/strategic conflicts. '
            'Production acceptance is not completion. Never invent IDs or fixed build orders.')
        metric = {'role': 'commander', 'usage': {}, 'input_json_bytes': json_bytes(context),
                  'system_prompt_bytes': len(prompt.encode()), 'valid': False}
        self.metrics.append(metric)
        started = time.perf_counter()
        try:
            result = self.llm.complete_json(prompt, context)
        finally:
            metric['latency_seconds'] = time.perf_counter() - started
        metric.update(usage=result.usage, latency_seconds=result.latency_seconds)
        identifiers = result.decision.get('selected_ids')
        if (not isinstance(identifiers, list) or any(not isinstance(i, str) for i in identifiers)
                or len(set(identifiers)) != len(identifiers)):
            raise ValueError('Invalid commander selection')
        by_id = {c.proposal.proposal_id: c for c in candidates}
        if not set(identifiers) <= by_id.keys():
            raise ValueError('Commander invented a proposal ID')
        selected = [by_id[i] for i in identifiers]
        if conflicts(selected, state):
            raise ValueError('Commander selection still conflicts')
        directive = result.decision.get('directive', '')
        if not isinstance(directive, str) or len(directive) > 1000:
            raise ValueError('Invalid commander directive')
        board.directive = directive
        metric['valid'] = True
        board.arbitrated_replies.update(m['message_id'] for m in board.messages.values()
                                        if m['kind'] == 'reply')
        return [c.proposal for c in selected]


def final_actions(candidates: list[Candidate]) -> tuple[list[dict], list[str]]:
    actions, owners = [], []
    for candidate in candidates:
        actions.extend(candidate.actions)
        owners.extend([candidate.proposal.proposal_id] * len(candidate.actions))
    # Reuse the shared total-action/schema guard as well as per-proposal validation.
    return validate_decision({'actions': actions})['actions'], owners
