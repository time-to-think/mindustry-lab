from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from uuid import uuid4

from ..config import AgentConfig
from ..http_client import HttpJsonError, MindustryClient
from ..llm import OpenAICompatibleLlm
from ..runner import JsonlRunLog, build_parser, decision_delay, utc_now
from .coordinator import Coordinator, conflicts, final_actions, prepare
from .memory import Scratchpad
from .roles import Roles
from .views import json_bytes, state_for_swarm
from .cases import SQLiteCaseMemory
from .fast_response import CoreEmergency, PollingLlm
from .schema import CONTRACT_VERSION
from .outcome import execution_summary
from .progress import NoActionGuard, collect_role_proposals


def ended(raw: dict, episode: str) -> bool:
    return (str(raw.get('episode_id')) != episode or bool(raw.get('game_over'))
            or raw.get('result') in {'won', 'lost'})


class SwarmExecutor:
    """The only game writer. No model or role receives the game client."""
    def __init__(self, game: MindustryClient, board: Scratchpad):
        self.game, self.board = game, board

    def submit(self, proposals: list, *, dry_run: bool = False) -> dict:
        raw = self.game.state()
        if ended(raw, self.board.episode_id) or not raw.get('playing'):
            record = {'kind': 'execution', 'reason': 'episode_ended_or_not_playing',
                      'submitted': False, 'actions': []}
            if ended(raw, self.board.episode_id):
                record['terminal_state'] = raw
            self.board.record(record)
            return record
        state = state_for_swarm(raw)
        candidates, rejected = prepare(proposals, raw, state, self.board)
        collisions = conflicts(candidates, state)
        # Revalidation may discover a new conflict. Defer its participants rather
        # than letting JSON ordering choose the winner or calling a stale commander.
        blocked = {pid for collision in collisions for pid in collision['proposal_ids']}
        for candidate in candidates:
            if candidate.proposal.proposal_id in blocked:
                rejected.append({'proposal_id': candidate.proposal.proposal_id,
                                 'reason': 'conflict_at_submission'})
        candidates = [c for c in candidates if c.proposal.proposal_id not in blocked]
        actions, owners = final_actions(candidates)
        record = {'kind': 'execution', 'observed_tick': raw['tick'],
                  'actions': actions, 'owners': owners, 'rejected': rejected,
                  'reservations': {c.proposal.proposal_id: {'resources': c.resources,
                                   'claims': sorted(c.claims)} for c in candidates},
                  'dry_run': dry_run, 'submitted': False, 'latest_state_preflight_passed': bool(actions)}
        if actions and not dry_run:
            request_id = str(uuid4())
            # Treat uncertain transport outcomes as attempted; never auto-replay.
            self.board.submitted_ids.update(owners)
            record['request_id'] = request_id
            try:
                response = self.game.act(request_id, actions,
                                         expected_episode_id=self.board.episode_id,
                                         observed_tick=raw['tick'])
                record['submitted'] = True
            except HttpJsonError as error:
                response = {'error': 'submission_outcome_unknown', 'message': str(error), 'results': []}
            record['response'] = response
            by_index = {r['index']: r for r in response.get('results', []) if 'index' in r}
            record['action_outcomes'] = [
                {'proposal_id': owner, 'action_index': index,
                 'result': by_index.get(index, {'ok': False, 'error': 'missing_or_unknown_result'})}
                for index, owner in enumerate(owners)
            ]
            for owner in set(owners):
                results = [r['result'] for r in record['action_outcomes'] if r['proposal_id'] == owner]
                if results and all(r.get('ok') is True for r in results):
                    self.board.successful_ids.add(owner)
                    candidate = next(c for c in candidates if c.proposal.proposal_id == owner)
                    self.board.active_plans[owner] = {
                        'episode_id': self.board.episode_id, 'status': 'active',
                        'goal': candidate.proposal.goal, 'expires_tick': candidate.proposal.expires_tick,
                        'actions': candidate.actions, 'confirmed_tick': response.get('tick', raw['tick']),
                    }
                    while len(self.board.active_plans) > 32:
                        self.board.active_plans.pop(next(iter(self.board.active_plans)))
        self.board.record(record)
        return record


def run(config: AgentConfig, *, once: bool, dry_run: bool, max_turns: int | None,
        case_db: Path | None = None, environment_id: str = '', fast_response: bool = False,
        poll_seconds: float = 1, structured_output: bool = False):
    if max_turns is not None and max_turns < 1:
        raise ValueError('max_turns must be positive')
    if case_db is not None and (not environment_id.strip() or not case_db.is_file()):
        raise ValueError('Case retrieval requires an existing database and --environment-id')
    if fast_response and poll_seconds < 0.1:
        raise ValueError('Emergency polling must be at least 0.1 seconds')
    game = MindustryClient(config.game_url, config.game_token, config.game_team)
    llm = OpenAICompatibleLlm(
        base_url=config.llm_base_url, api_key=config.llm_api_key, model=config.llm_model,
        timeout_seconds=config.llm_timeout_seconds, max_tokens=config.llm_max_tokens,
        reasoning_effort=config.llm_reasoning_effort, json_mode=config.json_mode,
    )
    initial = game.state()
    if initial.get('game_mode_variant', {}).get('id') != 'stockpile_rts_pvp':
        raise ValueError('Initial swarm stage supports stockpile_rts_pvp only')
    episode = str(initial['episode_id'])
    board = Scratchpad(episode)
    executor = SwarmExecutor(game, board)
    log = JsonlRunLog(config.run_dir, episode, config.llm_model)
    log.write({'kind': 'run_start', 'at': utc_now(), 'episode_id': episode,
               'mode': 'swarm', 'model': config.llm_model, 'team': config.game_team,
               'cross_episode_memory': case_db is not None, 'dry_run': dry_run,
               'structured_output': structured_output, 'action_contract_version': CONTRACT_VERSION,
               'max_output_tokens': config.llm_max_tokens,
               'environment_id': environment_id, 'fast_response': fast_response})
    fast_executions: list[dict] = []
    terminal_states: list[dict] = []
    emergency = CoreEmergency(episode)
    emergency.observe(initial)

    def poll_emergency():
        if terminal_states:
            return
        try:
            latest = game.state()
            if ended(latest, episode):
                terminal_states.append(latest)
                return
            proposal = emergency.observe(latest)
            if proposal is not None and board.asset_locks.get('core_unit', -1) < latest['tick']:
                result = executor.submit([proposal], dry_run=dry_run)
                fast_executions.append(result)
                if proposal.proposal_id in board.submitted_ids:
                    board.asset_locks['core_unit'] = proposal.expires_tick
        except (ValueError, KeyError, TypeError, HttpJsonError) as error:
            board.record({'kind': 'emergency_poll_error', 'error': str(error)})

    model = PollingLlm(llm, poll_emergency, interval_seconds=poll_seconds) if fast_response else llm
    memory = SQLiteCaseMemory(case_db, readonly=True) if case_db is not None else None
    roles, coordinator = Roles(model, memory, structured=structured_output), Coordinator(model)
    turn = 0
    reason = 'turn_limit'
    while max_turns is None or turn < max_turns:
        raw = {**game.state(), 'environment_id': environment_id}
        if ended(raw, episode):
            reason = 'episode_ended'
            log.write({'kind': 'terminal_observation', 'state': raw})
            break
        if not raw.get('playing'):
            if once:
                raise RuntimeError('Mindustry has no actively playing map')
            time.sleep(2)
            continue
        state = state_for_swarm(raw)
        if fast_response:
            emergency.observe(raw)
        fast_executions.clear()
        board.expire(state['tick'])
        roles.metrics, coordinator.metrics = [], []
        roles.responses = []
        coordinator.last_conflicts = []
        coordinator.last_decision = {'commander_called': False, 'reasons': [], 'selection': 'no_candidates'}
        turn_started = time.perf_counter()
        progress_report = {'status': 'not_checked'}
        proposals, changed = [], False
        rejected, selected = [], []
        errors = []
        def refresh_role_state():
            latest = game.state()
            if ended(latest, episode):
                terminal_states.append(latest)
                return {**state_for_swarm(latest), 'game_over': True}
            return state_for_swarm({**latest, 'environment_id': environment_id})

        proposals, changed, successful_roles, errors = collect_role_proposals(
            roles, state, board, refresh_state=refresh_role_state, should_stop=lambda: bool(terminal_states))
        try:
            # A second snapshot before arbitration discards proposals that expired
            # while the roles were thinking. Executor refreshes again afterwards.
            current_raw = game.state()
            if ended(current_raw, episode):
                reason = 'episode_ended_during_inference'
                log.write({'kind': 'terminal_observation', 'state': current_raw})
                log.write({'kind': 'turn_discarded', 'turn': turn, 'state': raw,
                           'metrics': roles.metrics + coordinator.metrics,
                           'model_responses': roles.responses,
                           'emergency_executions': list(fast_executions)})
                break
            current = state_for_swarm(current_raw)
            recovery_started = time.perf_counter()
            if not any(item.get('submitted') for item in fast_executions):
                proposals, recovery_changed, progress_report = NoActionGuard().recover(
                    roles, current, board, proposals, successful_roles=successful_roles,
                    refresh_state=refresh_role_state)
                changed |= recovery_changed
                errors.extend(progress_report.get('errors', []))
                if progress_report.get('corrected_roles'):
                    current_raw = game.state()
                    if ended(current_raw, episode):
                        reason = 'episode_ended_during_progress_recovery'
                        log.write({'kind': 'terminal_observation', 'state': current_raw})
                        log.write({'kind': 'turn_discarded', 'turn': turn, 'state': raw,
                                   'metrics': roles.metrics, 'progress_check': progress_report})
                        break
                    current = state_for_swarm(current_raw)
            else:
                progress_report = {'status': 'emergency_response_in_turn'}
            progress_report['latency_seconds'] = time.perf_counter() - recovery_started
            candidates, rejected = prepare(proposals, current_raw, current, board)
            board.record({'kind': 'arbitration_preflight', 'rejected': rejected})
            selected = coordinator.choose(candidates, current, board, changed) if candidates else []
            selected_ids = {p.proposal_id for p in selected}
            board.record({'kind': 'arbitration', 'deferred_ids': [
                c.proposal.proposal_id for c in candidates if c.proposal.proposal_id not in selected_ids],
                'directive': board.directive})
            execution = executor.submit(selected, dry_run=dry_run)
        except (ValueError, KeyError, TypeError, HttpJsonError) as error:
            errors.append({'role': 'coordination_or_execution', 'error': str(error)})
            execution = {'submitted': False, 'error': str(error)}
            board.record({'kind': 'turn_error', **execution})
        outcome = execution_summary(proposals, selected, rejected, execution, errors)
        log.write({'kind': 'turn', 'at': utc_now(), 'turn': turn, 'episode_id': episode,
                   'state': raw, 'proposals': [p.record() for p in proposals],
                   'scratchpad': board.snapshot(), 'execution': execution, 'errors': errors,
                   'arbitration_rejected': rejected, 'execution_summary': outcome,
                   'coordination_conflicts': coordinator.last_conflicts,
                   'arbitration_decision': coordinator.last_decision,
                   'selected_proposal_ids': [p.proposal_id for p in selected],
                   'metrics': roles.metrics + coordinator.metrics,
                   'progress_check': progress_report,
                   'turn_latency_seconds': time.perf_counter() - turn_started,
                   'sequential_role_latency_seconds': sum(m.get('latency_seconds', 0) for m in roles.metrics),
                   'model_responses': roles.responses,
                   'emergency_executions': list(fast_executions),
                   'raw_state_bytes': json_bytes(raw), 'common_state_bytes': json_bytes(state)})
        print(f'swarm turn={turn} proposals={len(proposals)} submitted={execution.get("submitted", False)} '
              f'errors={len(errors)} progress={progress_report.get("status")} role_calls={len(roles.metrics)} '
              f'generated_proposals={outcome["generated_proposals"]} selected_proposals={outcome["selected_proposals"]} '
              f'executable_actions={outcome["executable_actions"]} rejected_proposals={outcome["rejected_proposals"]} '
              f'dry_run_success={outcome["dry_run_success"]}')
        turn += 1
        if execution.get('terminal_state'):
            log.write({'kind': 'terminal_observation', 'state': execution['terminal_state']})
            reason = 'episode_ended_during_submission'
            break
        if once:
            break
        if max_turns is None or turn < max_turns:
            time.sleep(decision_delay(raw, config.decision_interval_seconds, 0))
    log.write({'kind': 'run_end', 'at': utc_now(), 'reason': reason, 'turns': turn})
    return log.path


def main() -> None:
    parser = build_parser()
    parser.description = 'Run logical role agents against one shared OpenAI-compatible endpoint.'
    parser.add_argument('--case-db', type=Path, help='Opt-in read-only verified case database')
    parser.add_argument('--environment-id', default='', help='Reviewed game/plugin commits and rules revision')
    parser.add_argument('--fast-response', action='store_true', help='Poll during inference for observed core damage')
    parser.add_argument('--poll-seconds', type=float, default=1, help='Emergency state polling interval (default: 1)')
    parser.add_argument('--structured-output', action='store_true', help='Use optional local JSON-schema output grammar')
    args = parser.parse_args()
    config = AgentConfig.from_env()
    config = replace(config, llm_model=args.model or config.llm_model,
                     llm_reasoning_effort=args.reasoning_effort or config.llm_reasoning_effort,
                     game_team=args.team or config.game_team,
                     game_token=args.game_token if args.game_token is not None else config.game_token)
    run(config, once=args.once, dry_run=args.dry_run, max_turns=args.max_turns,
        case_db=args.case_db, environment_id=args.environment_id,
        fast_response=args.fast_response, poll_seconds=args.poll_seconds, structured_output=args.structured_output)


if __name__ == '__main__':
    main()
