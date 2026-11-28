"""Liveness regression tests: no scripted opening or automatic action selection."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_swarm import llm_result
from test_swarm_action_contract import Draft202012Validator, api_fixture, response
from mindustry_agent.config import AgentConfig
from mindustry_agent.swarm.coordinator import prepare
from mindustry_agent.swarm.dry_run import dry_run
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.progress import NoActionGuard, collect_role_proposals, progress_facts
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.runner import SwarmExecutor, run
from mindustry_agent.swarm.report import summarize
from mindustry_agent.swarm.views import state_for_swarm
from mindustry_agent.swarm.schema import observed_action_shapes


def initial_state():
    raw = api_fixture()
    raw['buildings'] = [{'block': 'core-shard', 'x': 5, 'y': 5}]
    raw['core'].update(x=5, y=5)
    raw['friendly_units'] = [{'id': 90, 'type': 'gamma', 'commandable': False, 'health': 200}]
    raw['rts_squads'] = []
    raw['enemy_units'] = []
    raw['core_defender'].update(type='gamma', active=True, task='idle')
    raw['rts_construction_queue'] = []
    raw['rts_training_queues'] = []
    raw['rts_upgrade_queues'] = []
    raw['defense_analysis'] = {}
    # Several arbitrary capabilities, not an asserted optimal choice or sequence.
    raw['valid_placement_samples'] = {'test-factory': [{'x': 30, 'y': 30}, {'x': 35, 'y': 35}],
                                      'second-factory': [{'x': 60, 'y': 30}]}
    raw['rts_control_points'] = [{'id': 'neutral', 'x': 50, 'y': 50, 'owner': 'neutral'}]
    return raw


def wait_reply():
    return {'phase': 'assessment', 'no_action_reason': 'No immediate action is required',
            'match_state': {'playing': True, 'paused': False, 'game_over': False},
            'no_action': {'code': 'no_commandable_assets', 'evidence_refs': ['commandable_combat_units']},
            'proposals': [], 'messages': []}


def read_role(context, options):
    if 'role' in context:
        return context['role']
    return json.loads(options['history'][0]['content'])['role']


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.raw = initial_state()
        self.state = state_for_swarm(self.raw)
        self.board = Scratchpad('match-a')

    def initial_waits(self, model=None):
        model = model or Mock()
        model.complete_json.return_value = llm_result(wait_reply())
        roles = Roles(model, structured=True)
        proposals, changed, successful, errors = collect_role_proposals(roles, self.state, self.board)
        self.assertFalse(errors)
        self.assertFalse(proposals)
        return roles, model, successful

    def test_idle_core_with_resources_and_anchors_triggers_general_check(self):
        facts = progress_facts(self.state, self.board)
        self.assertFalse(facts['has_active_progress'])
        self.assertTrue(facts['has_action_options'])
        self.assertTrue(facts['affordable_construction_without_army_or_queues'])
        self.assertEqual(facts['available_action_types']['production'], ['place'])
        roles, model, successful = self.initial_waits()
        _, _, report = NoActionGuard().recover(roles, self.state, self.board, [], successful_roles=successful)
        self.assertTrue(report['initial_stall'])
        self.assertEqual(report['status'], 'strategic_stall')
        self.assertEqual(model.complete_json.call_count, 3)

    def test_real_queues_allow_no_action_and_completed_history_does_not(self):
        for field, status in (('rts_construction_queue', 'queued'), ('rts_training_queues', 'training'),
                              ('rts_upgrade_queues', 'upgrading')):
            with self.subTest(field=field):
                state = deepcopy(self.state)
                state[field] = [{'status': status, 'remaining': 2, 'x': 30, 'y': 30, 'block': 'test-factory'}]
                roles, model, successful = self.initial_waits()
                _, _, report = NoActionGuard().recover(roles, state, self.board, [], successful_roles=successful)
                self.assertEqual(report['status'], 'waiting_for_verified_progress')
                self.assertEqual(model.complete_json.call_count, 2)
        state = deepcopy(self.state)
        state['rts_construction_queue'] = [{'status': 'completed', 'remaining': 0}]
        self.assertFalse(progress_facts(state, self.board)['has_active_progress'])

    def test_living_moving_or_engaging_squad_allows_wait_but_stalled_or_ready_does_not(self):
        for status, phase in (('moving_to_target', 'advancing'), ('engaging', 'engaging')):
            state = deepcopy(self.state)
            state['friendly_units'] += [{'id': 1, 'type': 'test-unit', 'commandable': True}]
            state['rts_squads'] = [{'squad_id': 'live', 'member_ids': [1], 'member_count': 1,
                                    'mode': 'attack_move', 'execution_status': status, 'operation_phase': phase}]
            roles, model, successful = self.initial_waits()
            _, _, report = NoActionGuard().recover(roles, state, self.board, [], successful_roles=successful)
            self.assertEqual(report['status'], 'waiting_for_verified_progress')
            self.assertEqual(model.complete_json.call_count, 2)
            state['rts_squads'][0].update(execution_status='no_distance_progress_for_5_seconds', operation_phase='stalled')
            self.assertFalse(progress_facts(state, self.board)['has_active_progress'])
            state['rts_squads'][0].update(execution_status='assembled_at_rally', operation_phase='ready', ready_for_new_order=True)
            self.assertFalse(progress_facts(state, self.board)['has_active_progress'])
            state['rts_squads'][0].update(member_ids=[999], ready_for_new_order=False, execution_status='engaging', operation_phase='engaging')
            self.assertFalse(progress_facts(state, self.board)['has_active_progress'])

    def test_capture_requires_living_members_and_actual_friendly_capture(self):
        state = deepcopy(self.state)
        state['friendly_units'] += [{'id': 1, 'type': 'test-unit', 'commandable': True, 'x': 50, 'y': 50}]
        state['rts_squads'] = [{'squad_id': 'capture', 'member_ids': [1], 'mode': 'defend',
                                'operation_phase': 'holding', 'execution_status': 'holding_target_area'}]
        state['rts_control_points'][0].update(capturing_team='sharded', capture_phase='capturing_neutral_point',
                                              capture_radius_tiles=8, combat_unit_presence={'sharded': 1})
        self.assertTrue(progress_facts(state, self.board)['has_active_progress'])
        state['rts_control_points'][0]['capturing_team'] = 'crux'
        self.assertFalse(progress_facts(state, self.board)['has_active_progress'])

    def test_no_offered_actions_allow_wait_without_any_repair(self):
        state = deepcopy(self.state)
        state.update(core_defender={}, rts_production_placement_options={}, rts_defense={})
        roles, model, successful = self.initial_waits()
        _, _, report = NoActionGuard().recover(roles, state, self.board, [], successful_roles=successful)
        self.assertEqual(report['status'], 'no_observed_action_options')
        self.assertEqual(model.complete_json.call_count, 2)

    def test_initial_core_is_not_presented_as_its_own_supply_destination(self):
        branches = observed_action_shapes('combat', self.state)
        self.assertFalse(any(b['properties'].get('mode', {}).get('const') == 'supply' for b in branches))

    def test_recovery_is_once_per_role_even_if_guard_is_called_twice(self):
        roles, model, successful = self.initial_waits()
        guard = NoActionGuard()
        for _ in range(2):
            _, _, report = guard.recover(roles, self.state, self.board, [], successful_roles=successful)
            self.assertEqual(report['status'], 'strategic_stall')
        self.assertEqual(model.complete_json.call_count, 3)
        self.assertEqual(sum(m['role'] == 'combat' for m in roles.metrics), 1)
        self.assertEqual(sum(m['role'] == 'production' for m in roles.metrics), 2)
        feedback = model.complete_json.call_args.args[1]
        self.assertEqual(set(feedback), {'authoritative_facts', 'match_progress_is_stopped', 'available_action_types', 'victory_objective',
                                         'why_previous_no_action_is_insufficient', 'request'})
        self.assertNotIn('place test-factory', json.dumps(feedback))

    def test_contract_correction_and_progress_correction_share_the_same_budget(self):
        model = Mock()
        invalid = response('combat', {'type': 'train_units', 'unit': 'test-unit', 'count': 1, 'x': 1, 'y': 1})
        model.complete_json.side_effect = [llm_result(invalid), llm_result(wait_reply()),
                                           llm_result(wait_reply()), llm_result(wait_reply())]
        roles = Roles(model)
        _, _, successful, errors = collect_role_proposals(roles, self.state, self.board)
        self.assertFalse(errors)
        _, _, report = NoActionGuard().recover(roles, self.state, self.board, [], successful_roles=successful)
        self.assertEqual(report['skipped_roles'][0]['role'], 'combat')
        self.assertEqual(model.complete_json.call_count, 4)
        self.assertEqual(report['status'], 'strategic_stall')

    def test_recovered_model_selected_place_passes_single_executor_without_code_choosing_a_build(self):
        for block, x, y in (('test-factory', 35, 35), ('second-factory', 60, 30)):
            with self.subTest(choice=block):
                roles, model, successful = self.initial_waits()
                chosen = response('production', {'type': 'place', 'block': block, 'x': x, 'y': y, 'rotation': 0})
                model.complete_json.side_effect = [llm_result(chosen)]
                board = self.board
                proposals, _, report = NoActionGuard().recover(roles, self.state, board, [], successful_roles=successful)
                self.assertEqual(report['status'], 'recovery_proposed')
                candidates, skips = prepare(proposals, self.raw, self.state, board)
                self.assertEqual(skips, [])
                self.assertEqual(candidates[0].actions[0]['block'], block)
                game = Mock()
                game.state.return_value = self.raw
                result = SwarmExecutor(game, board).submit(proposals, dry_run=True)
                self.assertEqual(result['actions'][0]['block'], block)
                game.act.assert_not_called()
                # Model output, not the checker, selected the different structure/anchor.
                self.board = Scratchpad('match-a')

    def test_new_combat_request_is_visible_to_production_recovery(self):
        request = wait_reply()
        request['messages'] = [{'message_id': 'troop-request', 'kind': 'request', 'to_role': 'production',
                                'expires_tick': 1900, 'goal': 'Create an offensive capability',
                                'evidence': 'No commandable troops exist', 'unit': 'test-unit',
                                'count': 2, 'needed_by_tick': 1900}]
        model = Mock()
        model.complete_json.side_effect = [llm_result(request), llm_result(wait_reply()), llm_result(wait_reply())]
        roles = Roles(model, structured=True)
        _, _, successful, errors = collect_role_proposals(roles, self.state, self.board)
        self.assertFalse(errors)
        NoActionGuard().recover(roles, self.state, self.board, [], successful_roles=successful)
        refreshed = json.loads(model.complete_json.call_args.kwargs['history'][0]['content'])
        self.assertEqual(refreshed['scratchpad']['messages'][0]['message_id'], 'troop-request')
        self.assertFalse(self.board.proposals)

    def test_textual_or_unsubmitted_plan_cannot_hide_a_stall(self):
        self.board.directive = 'We plan to win someday'
        self.board.active_plans['claim'] = {'episode_id': 'match-a', 'status': 'active',
                                            'expires_tick': 1900, 'goal': 'Construct something', 'actions': []}
        self.assertFalse(progress_facts(self.state, self.board)['has_active_progress'])
        state = deepcopy(self.state)
        state['rts_construction_queue'] = [{'status': 'queued', 'x': 30, 'y': 30, 'block': 'test-factory'}]
        self.board.active_plans['bound'] = {'episode_id': 'match-a', 'status': 'active', 'expires_tick': 1900,
                                            'actions': [{'type': 'place', 'x': 30, 'y': 30, 'block': 'test-factory'}]}
        self.assertEqual(progress_facts(state, self.board)['verified_plan_ids'], ['bound'])

    def test_runner_logs_strategic_stall_as_non_error_and_never_submits(self):
        model = Mock()
        model.complete_json.return_value = llm_result(wait_reply())
        game = Mock()
        game.state.return_value = self.raw
        with TemporaryDirectory() as directory:
            with patch('mindustry_agent.swarm.runner.MindustryClient', return_value=game), \
                 patch('mindustry_agent.swarm.runner.OpenAICompatibleLlm', return_value=model):
                path = run(replace(AgentConfig.from_env(), run_dir=Path(directory)),
                           once=True, dry_run=True, max_turns=1, structured_output=True)
            turn = next(row for row in map(json.loads, path.read_text().splitlines()) if row['kind'] == 'turn')
            summary = summarize([path])
        self.assertEqual(turn['errors'], [])
        self.assertEqual(turn['progress_check']['status'], 'strategic_stall')
        self.assertEqual(model.complete_json.call_count, 3)
        self.assertEqual(summary['execution']['strategic_stalls'], 1)
        self.assertEqual(summary['execution']['progress_correction_calls'], 1)
        self.assertFalse(turn['execution']['submitted'])
        game.act.assert_not_called()

    def test_role_observation_is_refreshed_before_production(self):
        roles, model = Roles(Mock()), Mock()
        roles.llm = model
        model.complete_json.return_value = llm_result(wait_reply())
        refreshed = deepcopy(self.state)
        refreshed['tick'] = 700
        collect_role_proposals(roles, self.state, self.board, refresh_state=lambda: refreshed)
        self.assertEqual(roles.responses[0]['observed_tick'], 100)
        self.assertEqual(roles.responses[1]['observed_tick'], 700)

    def test_safe_prompt_metadata_reduction_keeps_decision_facts(self):
        roles, model, _ = self.initial_waits()
        context = model.complete_json.call_args.args[1]
        self.assertEqual(context['current_state']['core'], self.state['core'])
        self.assertEqual(context['current_state']['rts_production_placement_options'], self.state['rts_production_placement_options'])
        self.assertNotIn('omitted_top_level_fields', context['current_state']['view_contract'])
        self.assertGreater(roles.metrics[-1]['view_metadata_bytes_removed'], 0)

    @unittest.skipUnless(Draft202012Validator, 'Install the optional test extra for independent schema checks')
    def test_frozen_dry_run_uses_the_whole_sequential_guard_without_game_writes(self):
        model = Mock(model='test-model')
        model.complete_json.return_value = llm_result(wait_reply())
        report = dry_run(model, self.raw, verify_schema=True)
        self.assertEqual(report['progress_check']['status'], 'strategic_stall')
        self.assertEqual(report['model_calls'], 3)
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['game_commands_submitted'], 0)
        self.assertFalse(report['execution_summary']['dry_run_success'])
        self.assertTrue(any(not c['valid'] for c in report['json_schema_checks']))

    def test_replayed_empty_replies_are_not_counted_as_real_model_calls(self):
        model = Mock(model='test-model')
        model.complete_json.return_value = llm_result(wait_reply())
        report = dry_run(model, self.raw, replay_no_action=True)
        self.assertEqual(report['replayed_empty_replies'], 2)
        self.assertEqual(report['model_calls'], 1)
        self.assertEqual(model.complete_json.call_count, 1)
        self.assertEqual(report['progress_check']['status'], 'strategic_stall')
        self.assertEqual(report['game_commands_submitted'], 0)


if __name__ == '__main__':
    unittest.main()
