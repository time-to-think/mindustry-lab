"""Evidence-based liveness checks. Never chooses a building, unit or game action."""
from __future__ import annotations

from .contracts import eligible_units, facilities
from .schema import observed_action_shapes
from ..http_client import HttpJsonError

VICTORY_OBJECTIVE = 'Destroy all opposing cores while preserving at least one friendly core.'
DEPENDENCY_ORDER = ('combat', 'production')


def active_work(state: dict) -> tuple[list[dict], list[dict]]:
    queues = []
    for field, active_status in (('rts_construction_queue', 'queued'),
                                 ('rts_training_queues', 'training'), ('rts_upgrade_queues', 'upgrading')):
        for queue in state.get(field) or []:
            if (queue.get('status') == active_status and queue.get('remaining', 1) > 0
                    and queue.get('current_building_exists') is not False):
                queues.append({'field': field, 'work': queue})
    live_ids = {u['id'] for u in eligible_units(state)}
    team = state.get('self_team')
    team = team.get('name') if isinstance(team, dict) else team
    capturing = [p for p in state.get('rts_control_points') or []
                 if p.get('capturing_team') == team and not p.get('contested')
                 and p.get('capture_phase') in {'capturing_neutral_point', 'neutralizing_enemy_owner'}
                 and (p.get('combat_unit_presence') or {}).get(team, 0) > 0]
    squads = []
    for squad in state.get('rts_squads') or []:
        members = set(squad.get('member_ids', [])) & live_ids
        if not members or squad.get('mode') == 'stop' or squad.get('ready_for_new_order'):
            continue
        phase, status = squad.get('operation_phase'), squad.get('execution_status')
        if phase in {'stalled', 'eliminated', 'empty', 'regrouped', 'ready'} or status == 'no_distance_progress_for_5_seconds':
            continue
        moving = (squad.get('moving_count', 0) > 0 or squad.get('engaging_count', 0) > 0
                  or status in {'moving_to_target', 'engaging'}
                  or phase in {'advancing', 'assembling', 'withdrawing', 'engaging'})
        capture = False
        for point in capturing:
            radius = point.get('capture_radius_tiles', 0)
            for unit in eligible_units(state):
                if unit['id'] in members and all(k in unit and k in point for k in ('x', 'y')):
                    capture |= (unit['x'] - point['x']) ** 2 + (unit['y'] - point['y']) ** 2 <= radius ** 2
        if moving or capture:
            squads.append(squad)
    return queues, squads


def plan_has_live_work(plan: dict, queues: list[dict], squads: list[dict], state: dict) -> bool:
    if (plan.get('status') != 'active' or plan.get('episode_id') != state.get('episode_id')
            or plan.get('expires_tick', -1) < state.get('tick', 0)):
        return False
    for action in plan.get('actions', []):
        kind = action.get('type')
        for item in queues:
            work = item['work']
            if kind == 'place' and item['field'] == 'rts_construction_queue':
                if all(work.get(k) == action.get(k) for k in ('x', 'y', 'block')):
                    return True
            if kind in {'train_units', 'upgrade_units'}:
                field = 'factory' if kind == 'train_units' else 'reconstructor'
                queue_field = 'rts_training_queues' if kind == 'train_units' else 'rts_upgrade_queues'
                if item['field'] == queue_field and all((work.get(field) or {}).get(k) == action.get(k) for k in ('x', 'y')):
                    return True
        if kind == 'command_units':
            if any(s.get('squad_id') == action.get('squad_id')
                   or bool(set(action.get('unit_ids', [])) & set(s.get('member_ids', []))) for s in squads):
                return True
    return False


def progress_facts(state: dict, board) -> dict:
    queues, squads = active_work(state)
    available = {role: sorted({b['properties']['type']['const'] for b in observed_action_shapes(role, state)})
                 for role in DEPENDENCY_ORDER}
    verified_plans = [identifier for identifier, plan in board.active_plans.items()
                      if plan_has_live_work(plan, queues, squads, state)]
    factory_count = len(facilities(state))
    bootstrap = (factory_count == 0 and not eligible_units(state) and not queues
                 and 'place' in available['production'])
    return {
        'observed_tick': state.get('tick'), 'victory_objective': VICTORY_OBJECTIVE,
        'active_queue_count': len(queues), 'active_queue_kinds': sorted({q['field'] for q in queues}),
        'active_squad_ids': [s['squad_id'] for s in squads], 'verified_plan_ids': verified_plans,
        'unverified_plan_ids': [p for p in board.active_plans if p not in verified_plans],
        'available_action_types': available,
        'commandable_combat_units': len(eligible_units(state)), 'existing_factories': factory_count,
        'affordable_construction_without_army_or_queues': bootstrap,
        'has_active_progress': bool(queues or squads or verified_plans),
        'has_action_options': any(available.values()),
        'match_state': {k: state.get(k) for k in ('playing', 'paused', 'game_over')},
        'note': 'Requests, unsubmitted proposals and a textual directive alone do not establish execution progress.',
    }


def recovery_eligibility(role: str, state: dict) -> tuple[bool, str]:
    """Select a role by current assets, never choose its strategy or action."""
    shapes = observed_action_shapes(role, state)
    if not shapes:
        return False, 'no_observed_action_options'
    if role == 'production':
        return True, 'observed_production_actions'
    if eligible_units(state) and any(b['properties']['type']['const'] == 'command_units' for b in shapes):
        return True, 'observed_commandable_troops'
    modes = {b['properties'].get('mode', {}).get('const') for b in shapes
             if b['properties']['type']['const'] == 'command_core_unit'}
    # An idle/defend command without a threat adds no progress. Mining/supply
    # branches already require observed resources/destinations in the common schema.
    if modes & {'mine', 'supply'}:
        return True, 'observed_core_work_options'
    if state.get('enemy_units') and (state.get('core_defender') or {}).get('active'):
        return True, 'observed_threat_and_active_defender'
    return False, 'no_executable_combat_progress; initial call already allowed a troop request'


class NoActionGuard:
    """One correction per role per turn, sharing the two-call contract-repair budget."""
    def __init__(self):
        self.attempted_roles: set[str] = set()

    def recover(self, roles, state: dict, board, proposals: list, *, successful_roles: set[str], refresh_state=None):
        facts = progress_facts(state, board)
        report = {'kind': 'progress_check', 'facts': facts, 'corrected_roles': [], 'errors': []}
        if proposals:
            report['status'] = 'proposals_present'
            return proposals, False, report
        if successful_roles != set(DEPENDENCY_ORDER):
            report['status'] = 'role_validation_incomplete'
            return proposals, False, report
        # Do not relabel preflight filtering of attempted actions as intentional waiting.
        latest = {role: next((m for m in reversed(roles.metrics) if m['role'] == role), {})
                  for role in DEPENDENCY_ORDER}
        if any((not m.get('valid') and m.get('disposition') != 'unjustified_no_action')
               or m.get('requested_proposals', 0) > 0 for m in latest.values()):
            report['status'] = 'action_validation_or_feasibility_rejection'
            return proposals, False, report
        if facts['has_active_progress']:
            report['status'] = 'waiting_for_verified_progress'
            return proposals, False, report
        if not facts['has_action_options']:
            report['status'] = 'no_observed_action_options'
            return proposals, False, report
        changed = False
        report['initial_stall'] = True
        recovered = list(proposals)
        production_first = (not eligible_units(state) and facts['existing_factories'] == 0
                            and facts['active_queue_count'] == 0
                            and 'place' in facts['available_action_types']['production'])
        order = ('production',) if production_first else ('production', 'combat')
        report['recovery_order'] = list(order)
        if production_first:
            report['skipped_roles'] = [{'role': 'combat', 'reason': 'production_can_progress_without_combat_troops'}]
        for role in order:
            if recovered:
                break
            if refresh_state is not None:
                state = refresh_state()
                board.expire(state['tick'])
                if state.get('game_over') or state.get('playing') is False:
                    report['status'] = 'episode_not_active'
                    board.record(report)
                    return recovered, changed, report
                facts = progress_facts(state, board)
                if facts['has_active_progress']:
                    report['status'] = 'waiting_for_newly_observed_progress'
                    board.record(report)
                    return recovered, changed, report
            eligible, why = recovery_eligibility(role, state)
            if not eligible:
                report.setdefault('skipped_roles', []).append({'role': role, 'reason': why})
                continue
            calls = sum(m['role'] == role for m in roles.metrics)
            if role in self.attempted_roles or calls >= 2:
                report.setdefault('exhausted_roles', []).append(role)
                continue
            self.attempted_roles.add(role)
            previous = latest[role].get('no_action_reason', '')
            from .authority import decision_brief
            feedback = {
                'authoritative_facts': decision_brief(role, state, board),
                'match_progress_is_stopped': True,
                'available_action_types': facts['available_action_types'][role],
                'victory_objective': VICTORY_OBJECTIVE,
                'why_previous_no_action_is_insufficient': (
                    'No active construction/training/upgrading, moving/engaging/capturing squad, or '
                    'server-backed active plan supports waiting. Available actions remain. Absence of '
                    f'immediate threats is not victory progress. Previous explanation: {previous[:500]}'),
                'request': ('Reconsider the current observation and choose a proposal that creates progress '
                            'using your role authority. No particular action or composition is prescribed. '
                            'If troops are unavailable, a grounded cross-role request is allowed. '
                            'If still returning no proposals, explain the remaining impediment explicitly.'),
            }
            try:
                offered, phase_changed = roles.propose(role, state, board, progress_feedback=feedback)
                recovered.extend(offered)
                changed |= phase_changed
                report['corrected_roles'].append(role)
            except (ValueError, KeyError, TypeError, HttpJsonError) as error:
                report['errors'].append({'role': role, 'error': str(error)})
        report['status'] = ('recovery_proposed' if recovered else
                            'recovery_validation_failed' if report['errors'] else 'strategic_stall')
        report['coordination_request_ids'] = [m['message_id'] for m in board.messages.values()
                                               if m['kind'] == 'request' and m['expires_tick'] >= state['tick']]
        board.record(report)
        return recovered, changed, report


def collect_role_proposals(roles, state: dict, board, *, refresh_state=None, should_stop=None):
    """Sequential calls preserve combat-request -> production-reply dependency."""
    proposals, changed, successful, errors = [], False, set(), []
    for index, role in enumerate(DEPENDENCY_ORDER):
        if should_stop is not None and should_stop():
            break
        try:
            if index and refresh_state is not None:
                state = refresh_state()
                board.expire(state['tick'])
                if should_stop is not None and should_stop():
                    break
            proposed, phase_changed = roles.propose(role, state, board)
            proposals.extend(proposed)
            changed |= phase_changed
            successful.add(role)
        except (ValueError, KeyError, TypeError, HttpJsonError) as error:
            errors.append({'role': role, 'error': str(error)})
            board.record({'kind': 'role_error', **errors[-1]})
    return proposals, changed, successful, errors
