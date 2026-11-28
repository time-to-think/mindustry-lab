"""Sequential model-only turn on a frozen replay state; never contacts a game API."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import time

from ..config import AgentConfig
from ..llm import OpenAICompatibleLlm
from .audit import states_from_logs
from .coordinator import Coordinator, prepare
from .memory import Scratchpad
from .progress import NoActionGuard, collect_role_proposals
from .roles import Roles
from .runner import SwarmExecutor
from .schema import CONTRACT_VERSION
from .outcome import execution_summary
from .views import state_for_swarm


class FrozenGame:
    def __init__(self, state: dict):
        self.snapshot = deepcopy(state)
        self.submissions = 0

    def state(self):
        return deepcopy(self.snapshot)

    def act(self, *args, **kwargs):
        self.submissions += 1
        raise AssertionError('Frozen replay cannot submit game actions')


class RecordedModel:
    def __init__(self, model):
        self.model = model
        self.schemas = []

    def complete_json(self, system, context, **kwargs):
        result = self.model.complete_json(system, context, **kwargs)
        self.schemas.append(kwargs.get('schema'))
        return result


def dry_run(model, raw: dict, *, verify_schema: bool = False, replay_no_action: bool = False, candidate_review: bool = False) -> dict:
    validator = None
    if verify_schema:
        from jsonschema import Draft202012Validator
        validator = Draft202012Validator
    recording = RecordedModel(model)
    roles = Roles(recording, structured=True, candidate_review=candidate_review)
    board = Scratchpad(str(raw['episode_id']))
    game = FrozenGame(raw)
    state = state_for_swarm(game.state())
    refresh = lambda: state_for_swarm(game.state())
    started = time.perf_counter()
    if replay_no_action:
        proposals, changed, successful, errors = [], False, {'combat', 'production'}, []
        for role in ('combat', 'production'):
            prior = {'phase': 'initial_assessment', 'no_action_reason': 'No immediate action is required',
                     'proposals': [], 'messages': []}
            metric = {'role': role, 'attempt': 1, 'replayed': True, 'usage': {}, 'latency_seconds': 0}
            roles._decode(prior, role, state, board, metric)
            roles.metrics.append(metric)
            roles.responses.append({'role': role, 'attempt': 1, 'replayed': True,
                                    'observed_tick': state['tick'], 'response': prior})
    else:
        proposals, changed, successful, errors = collect_role_proposals(roles, state, board, refresh_state=refresh)
    proposals, recovery_changed, progress = NoActionGuard().recover(roles, refresh(), board, proposals,
                                                    successful_roles=successful, refresh_state=refresh)
    errors.extend(progress.get('errors', []))
    candidates, rejected = prepare(proposals, raw, refresh(), board)
    coordinator = Coordinator(recording)
    selected = coordinator.choose(candidates, refresh(), board, changed or recovery_changed) if candidates else []
    execution = SwarmExecutor(game, board).submit(selected, dry_run=True)
    checks = []
    if validator:
        for response, schema in zip([r for r in roles.responses if not r.get('replayed')], recording.schemas):
            violations = list(validator(schema).iter_errors(response['response']))
            checks.append({'role': response['role'], 'attempt': response['attempt'], 'valid': not violations,
                           'errors': [e.message[:500] for e in violations[:3]]})
    return {
        'action_contract_version': CONTRACT_VERSION, 'model': model.model,
        'data_source': raw.get('data_source', 'provided replay snapshot'),
        'observation_tick': raw['tick'], 'frozen_replay': True, 'candidate_review': candidate_review,
        'wall_seconds': time.perf_counter() - started,
        'sequential_role_seconds': sum(m['latency_seconds'] for m in roles.metrics),
        'model_calls': sum(not m.get('replayed', False) for m in roles.metrics) + len(coordinator.metrics),
        'role_calls': sum(not m.get('replayed', False) for m in roles.metrics),
        'commander_calls': len(coordinator.metrics),
        'replayed_empty_replies': 2 if replay_no_action else 0, 'commander_called': bool(coordinator.metrics),
        'errors': errors, 'progress_check': progress, 'arbitration_decision': coordinator.last_decision,
        'proposals': [p.record() for p in proposals], 'ready_proposals': len(candidates),
        'readiness_rejections': rejected, 'arbitration_rejected': rejected,
        'selected_proposal_ids': [p.proposal_id for p in selected],
        'execution_summary': execution_summary(proposals, selected, rejected, execution, errors),
        'json_schema_checks': checks,
        'metrics': roles.metrics + coordinator.metrics, 'model_responses': roles.responses,
        'scratchpad': board.snapshot(), 'execution': execution,
        'game_commands_submitted': game.submissions,
        'limitations': 'Frozen selected replay state, not a live advancing match. '
                       'No live tick expiry, victory rate or strategic optimality is established.',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('state_log', type=Path)
    parser.add_argument('--turn-index', type=int, default=0, help='Zero-based recorded turn snapshot index')
    parser.add_argument('--base-url', default='http://127.0.0.1:11435/v1')
    parser.add_argument('--model', default='qwen3:14b')
    parser.add_argument('--max-tokens', type=int, default=4000)
    parser.add_argument('--verify-json-schema', action='store_true')
    parser.add_argument('--candidate-review', action='store_true', help='Diagnostic only: require one executable candidate per role with offered options, rather than evaluate willingness to act')
    parser.add_argument('--replay-no-action', action='store_true', help='Seed two labeled empty replies; real calls test only bounded recovery')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Output already exists; choose a new report path')
    snapshot = next((v for i, v in enumerate(states_from_logs([args.state_log])) if i == args.turn_index), None)
    if snapshot is None:
        parser.error('No turn state found in replay input')
    config = AgentConfig.from_env()
    model = OpenAICompatibleLlm(base_url=args.base_url, api_key=config.llm_api_key, model=args.model,
                               timeout_seconds=config.llm_timeout_seconds, max_tokens=args.max_tokens,
                               reasoning_effort='none', json_mode=True)
    result = dry_run(model, snapshot[2], verify_schema=args.verify_json_schema, replay_no_action=args.replay_no_action, candidate_review=args.candidate_review)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'output': str(args.output), 'calls': result['model_calls'],
                      'ready_proposals': result['ready_proposals'], 'errors': len(result['errors']),
                      **result['execution_summary'],
                      'role_calls': result['role_calls'], 'commander_calls': result['commander_calls'],
                      'progress_status': result['progress_check']['status'], 'game_commands_submitted': 0}))


if __name__ == '__main__':
    main()
