"""Server-grounded waiting evidence and explicit factual contradiction checks."""
from __future__ import annotations

import re
from .contracts import eligible_units, placement_choices


def decision_brief(role, state, board):
    from .progress import progress_facts
    facts = progress_facts(state, board)
    return {'match_state': {k: state.get(k) for k in ('playing', 'paused', 'game_over')},
        'objective': facts['victory_objective'], 'observed_tick': state['tick'],
        'owned_building_count': len(state.get('buildings', [])),
        'core_only': len(state.get('buildings', [])) == 1 and
                     str(state['buildings'][0].get('block', '')).startswith('core-'),
        'core_items': state.get('core', {}).get('items', {}),
        'active_queue_count': facts['active_queue_count'], 'existing_factories': facts['existing_factories'],
        'commandable_combat_units': facts['commandable_combat_units'],
        'active_squad_ids': facts['active_squad_ids'], 'verified_plan_ids': facts['verified_plan_ids'],
        'available_action_types': facts['available_action_types'][role],
        'server_placement_candidate_counts': {k: len(v) for k, v in placement_choices(state).items()},
        'affordable_construction_available': facts['affordable_construction_without_army_or_queues'],
        'waiting_changes_nothing': not facts['has_active_progress'],
        'authority': 'Server facts, never infer paused/game-over from idle units or empty queues.'}


def no_action_contract(role, state, board):
    brief = decision_brief(role, state, board)
    from .progress import progress_facts
    facts = progress_facts(state, board)
    codes, refs = [], ['match_state', 'available_action_types', 'commandable_combat_units',
                       'active_queue_count', 'active_squad_ids', 'verified_plan_ids']
    if brief['available_action_types']:
        codes.append('acting')
    else:
        codes.append('no_executable_actions')
    if facts['has_active_progress']:
        codes.append('waiting_for_verified_work')
    if role == 'combat' and not eligible_units(state):
        codes.append('no_commandable_assets')
    if state.get('playing') is False or state.get('paused') is True or state.get('game_over') is True:
        codes = ['match_not_active']
    contract = {'type': 'object', 'properties': {
        'code': {'enum': codes},
        'evidence_refs': {'type': 'array', 'items': {'enum': refs}, 'minItems': 1, 'maxItems': 6}},
        'required': ['code', 'evidence_refs'], 'additionalProperties': False}
    # No dependency-wait code until a real, live dependency can be proved. Intent
    # or a request alone must never suppress progress.
    return contract, brief


def assess_response(raw, role, state, board):
    contract, brief = no_action_contract(role, state, board)
    issues = []
    claims = raw.get('match_state')
    if (not isinstance(claims, dict) or set(claims) != set(brief['match_state'])
            or any(type(claims[k]) is not type(v) or claims[k] != v for k, v in brief['match_state'].items())):
        issues.append('missing_or_contradictory_authoritative_match_state')
    explanation = raw.get('no_action')
    if not isinstance(explanation, dict):
        issues.append('no_action_must_be_structured')
        explanation = {}
    code = explanation.get('code')
    if code not in contract['properties']['code']['enum']:
        issues.append('no_action_code_not_supported_by_current_server_facts')
    refs = explanation.get('evidence_refs')
    allowed = contract['properties']['evidence_refs']['items']['enum']
    if not isinstance(refs, list) or not refs or any(r not in allowed for r in refs):
        issues.append('missing_or_unknown_no_action_evidence_refs')
    if bool(raw.get('proposals')) != (code == 'acting'):
        issues.append('acting_code_and_proposals_disagree')
    if code == 'acting' and raw.get('no_action_reason', '').strip():
        issues.append('no_action_reason_present_while_acting')
    texts = [raw.get('no_action_reason', '')]
    for p in raw.get('proposals', []):
        if not isinstance(p, dict):
            issues.append('invalid_proposal_record')
            continue
        texts.extend([p.get('goal', ''), *p.get('evidence', [])])
    for m in raw.get('messages', []) or []:
        if not isinstance(m, dict):
            issues.append('invalid_message_record')
            continue
        texts.extend([m.get('goal', ''), m.get('evidence', '')])
    # Supplemental conservative lint, not the primary waiting authority. Check
    # explicit factual assertions with negation, rather than one literal sentence.
    for text in texts:
        if not isinstance(text, str):
            continue
        positive_pause = re.search(r'\b(?:match|game)\s+(?:is|remains|has been)\s+(?:currently\s+)?paused\b|'
                                   r'경기.{0,8}일시\s*정지(?:되어|된|\s*상태)', text, re.I)
        if state.get('paused') is False and positive_pause:
            issues.append('text_claims_paused_but_server_paused_false')
        if state.get('game_over') is False and re.search(r'\b(?:match|game)\s+(?:is\s+over|has ended)\b', text, re.I):
            issues.append('text_claims_game_over_but_server_game_over_false')
        if state.get('playing') is True and re.search(r'\b(?:match|game)\s+is\s+not\s+(?:playing|running)\b', text, re.I):
            issues.append('text_claims_not_playing_but_server_playing_true')
    return {'valid': not issues, 'code': code, 'issues': sorted(set(issues)), 'authoritative_facts': brief}
