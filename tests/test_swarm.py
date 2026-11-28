from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock, patch

from mindustry_agent.config import AgentConfig
from mindustry_agent.http_client import HttpJsonError
from mindustry_agent.llm import OpenAICompatibleLlm
from mindustry_agent.swarm.coordinator import Coordinator, conflicts, prepare
from mindustry_agent.swarm.memory import Scratchpad, VerifiedCase
from mindustry_agent.swarm.proposals import Proposal
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.report import summarize
from mindustry_agent.swarm.runner import SwarmExecutor, run
from mindustry_agent.swarm.views import json_bytes, role_view, state_for_swarm


def fixture():
    return {
        'episode_id': 'match-a', 'playing': True, 'paused': False, 'game_over': False, 'tick': 100, 'self_team': 'sharded',
        'rules': {'pvp': True}, 'game_mode_variant': {'id': 'stockpile_rts_pvp'},
        'core': {'x': 0, 'y': 0, 'items': {'copper': 100, 'lead': 100}},
        'action_contract': {'max_actions': 30},
        'available_blocks': [
            {'name': 'test-factory', 'size': 3, 'cost': {'lead': 50}, 'affordable_now': True,
             'unit_plans': [{'unit': 'test-unit', 'item_cost': {'copper': 30}, 'time_seconds': 5,
                             'unit_stats': {'health': 100, 'movement': 'ground'}}]},
        ],
        'buildings': [{'block': 'test-factory', 'x': 10, 'y': 10},
                      {'block': 'test-factory', 'x': 20, 'y': 20}],
        'friendly_units': [{'id': 1, 'type': 'test-unit', 'x': 5, 'y': 5, 'health': 100,
                            'max_health': 100, 'commandable': True}],
        'enemy_units': [], 'rts_squads': [], 'rts_training_queues': [],
        'rts_upgrade_queues': [], 'rts_construction_queue': [],
    }


def train(x=10, y=10, count=2):
    return {'type': 'train_units', 'x': x, 'y': y, 'unit': 'test-unit', 'count': count}


def command():
    return {'type': 'command_units', 'unit': 'all', 'unit_ids': [1], 'squad_id': 'center',
            'mode': 'defend', 'target_x': 15, 'target_y': 15, 'max_units': 1}


def proposal(identifier='p1', role='production', action=None, **changes):
    raw = {'role': role, 'proposal_id': identifier, 'observed_tick': 100, 'expires_tick': 200,
           'goal': 'Current evidence-based objective', 'evidence': ['Observed free slot'],
           'required_resources': {}, 'required_unit_ids': [], 'actions': [action or train()],
           'preconditions': [], 'depends_on': [], 'exclusive_keys': []}
    raw.update(changes)
    return Proposal.parse(raw, role, 100)


def llm_result(decision):
    if 'phase' in decision:
        for p in decision.get('proposals', []):
            p.setdefault('command_intents', [])
        decision.setdefault('match_state', {'playing': True, 'paused': False, 'game_over': False})
        decision.setdefault('no_action', {'code': 'acting' if decision.get('proposals') else 'no_executable_actions',
                                          'evidence_refs': ['available_action_types']})
    return SimpleNamespace(decision=decision, latency_seconds=0.02,
                           usage={'prompt_tokens': 123, 'completion_tokens': 20})


class SwarmTest(unittest.TestCase):
    def setUp(self):
        self.raw = fixture()
        self.state = state_for_swarm(self.raw)
        self.board = Scratchpad('match-a')

    def prepare(self, proposals):
        return prepare(proposals, self.raw, self.state, self.board)

    def test_merge_independent_roles_without_commander(self):
        candidates, rejected = self.prepare([proposal(), proposal('c1', 'combat', command())])
        self.assertEqual(rejected, [])
        llm = Mock()
        selected = Coordinator(llm).choose(candidates, self.state, self.board, False)
        self.assertEqual(len(selected), 2)
        llm.complete_json.assert_not_called()

    def test_aggregate_costs_use_server_catalog_not_model_reservations(self):
        candidates, rejected = self.prepare([proposal(), proposal('p2', action=train(20, 20))])
        self.assertEqual(rejected, [])
        collision = conflicts(candidates, self.state)
        self.assertEqual(collision[0]['reason'], 'shared_resource_budget')
        self.assertEqual(candidates[0].resources['copper'], 60)
        llm = Mock()
        llm.complete_json.return_value = llm_result({'selected_ids': ['p2'], 'directive': 'Delay first queue'})
        self.assertEqual(Coordinator(llm).choose(candidates, self.state, self.board, False)[0].proposal_id, 'p2')
        self.assertEqual(self.board.directive, 'Delay first queue')

    def test_same_factory_squad_and_implicit_unit_selection_conflict(self):
        for proposals in ([proposal(), proposal('p2')],
                          [proposal('c1', 'combat', command()), proposal('c2', 'combat', command())],
                          [proposal('c1', 'combat', command()), proposal('c2', 'combat', {
                              **command(), 'squad_id': 'other', 'unit_ids': []})]):
            candidates, _ = self.prepare(proposals)
            self.assertTrue(conflicts(candidates, self.state))

    def test_same_construction_queue_requires_priority_even_at_different_tiles(self):
        candidates, rejected = self.prepare([
            proposal('p1', action={'type': 'place', 'block': 'test-factory', 'x': 30, 'y': 30}),
            proposal('p2', action={'type': 'place', 'block': 'test-factory', 'x': 40, 'y': 40}),
        ])
        self.assertEqual(rejected, [])
        self.assertIn('construction_queue_order', conflicts(candidates, self.state)[0]['claims'])

    def test_expiry_preconditions_missing_units_and_dependencies_fail_closed(self):
        proposals = [proposal('expired', expires_tick=100),
                     proposal('conditional', preconditions=[{'path': ['core', 'items', 'copper'],
                                                             'op': 'gte', 'value': 101}]),
                     proposal('unit', required_unit_ids=[999]),
                     proposal('dependent', depends_on=['unexecuted'])]
        self.state['tick'] = 101
        candidates, rejected = self.prepare(proposals)
        self.assertEqual(candidates, [])
        self.assertEqual(len(rejected), 4)

    def test_invalid_role_expiry_and_conditions_rejected(self):
        for changes in ({'expires_tick': float('nan')}, {'observed_tick': 90},
                        {'required_resources': {'copper': -1}},
                        {'preconditions': [{'path': ['core'], 'op': 'eval'}]}):
            with self.assertRaises(ValueError):
                proposal(**changes)
        with self.assertRaises(ValueError):
            proposal('invalid', 'combat', train())

    def test_latest_busy_factory_and_expired_proposal_never_submitted(self):
        latest = deepcopy(self.raw)
        latest['tick'] = 201
        game = Mock()
        game.state.return_value = latest
        result = SwarmExecutor(game, self.board).submit([proposal()])
        self.assertFalse(result['submitted'])
        self.assertEqual(result['rejected'][0]['reason'], 'proposal_expired_or_future')
        game.act.assert_not_called()
        latest['tick'] = 101
        latest['rts_training_queues'] = [{'factory': {'x': 10, 'y': 10}, 'status': 'training'}]
        result = SwarmExecutor(game, self.board).submit([proposal()])
        self.assertEqual(result['rejected'][0]['reason'], 'common_preflight')
        game.act.assert_not_called()

    def test_single_submission_feedback_duplicate_and_failure_mapping(self):
        game = Mock()
        game.state.return_value = self.raw
        game.act.return_value = {'results': [{'index': 0, 'ok': True},
                                             {'index': 1, 'ok': False, 'error': 'target_gone'}]}
        executor = SwarmExecutor(game, self.board)
        proposals = [proposal(), proposal('c1', 'combat', command())]
        result = executor.submit(proposals)
        self.assertEqual(game.act.call_count, 1)
        self.assertEqual(result['action_outcomes'][1]['proposal_id'], 'c1')
        self.assertEqual(self.board.successful_ids, {'p1'})
        self.assertEqual(game.act.call_args.kwargs['expected_episode_id'], 'match-a')
        executor.submit(proposals)
        self.assertEqual(game.act.call_count, 1)

    def test_uncertain_http_submission_is_not_replayed(self):
        game = Mock()
        game.state.return_value = self.raw
        game.act.side_effect = HttpJsonError('timeout')
        executor = SwarmExecutor(game, self.board)
        first = executor.submit([proposal()])
        self.assertEqual(first['response']['error'], 'submission_outcome_unknown')
        executor.submit([proposal()])
        self.assertEqual(game.act.call_count, 1)
        self.assertFalse(self.board.successful_ids)

    def test_dry_run_and_episode_rotation_do_not_write(self):
        game = Mock()
        game.state.return_value = self.raw
        executor = SwarmExecutor(game, self.board)
        self.assertFalse(executor.submit([proposal()], dry_run=True)['submitted'])
        self.assertEqual(self.board.submitted_ids, set())
        game.state.return_value = {**self.raw, 'episode_id': 'match-b'}
        self.assertFalse(executor.submit([proposal()])['submitted'])
        game.act.assert_not_called()
        self.assertEqual(Scratchpad('match-b').snapshot()['messages'], [])

    def test_final_new_resource_conflict_is_deferred(self):
        game = Mock()
        game.state.return_value = self.raw
        result = SwarmExecutor(game, self.board).submit([proposal(), proposal('p2', action=train(20, 20))])
        self.assertEqual(len(result['rejected']), 2)
        game.act.assert_not_called()

    def test_standing_order_suppressed_by_common_preflight(self):
        self.raw['rts_squads'] = [{'squad_id': 'center', 'member_ids': [1], 'member_count': 1,
                                    'mode': 'defend', 'target': {'x': 15, 'y': 15}, 'engagement_radius': 14}]
        game = Mock()
        game.state.return_value = self.raw
        action = {**command(), 'unit_ids': []}
        result = SwarmExecutor(game, self.board).submit([proposal('c', 'combat', action)])
        self.assertEqual(result['rejected'][0]['skips'][0]['reason'], 'standing_squad_order_already_active')
        game.act.assert_not_called()

    def test_request_capacity_conflict_calls_commander_but_phase_alone_does_not(self):
        self.board.add_messages([{'message_id': 'r', 'kind': 'request', 'to_role': 'production',
                                 'expires_tick': 200, 'goal': 'Central attack', 'evidence': 'Needs reinforcements',
                                 'unit': 'test-unit', 'count': 6, 'needed_by_tick': 180}], 'combat', 100)
        self.board.add_messages([{'message_id': 'reply', 'kind': 'reply', 'to_role': 'combat',
                                 'expires_tick': 200, 'goal': 'Central attack', 'evidence': 'Only 100 copper',
                                 'reply_to': 'r', 'feasible_count': 3, 'estimated_ready_tick': 300}], 'production', 100)
        llm = Mock()
        llm.complete_json.return_value = llm_result({'selected_ids': [], 'directive': 'Reassess timing'})
        coordinator = Coordinator(llm)
        coordinator.choose([], self.state, self.board, False)
        self.assertEqual(llm.complete_json.call_count, 1)
        coordinator.choose([], self.state, self.board, False)
        self.assertEqual(llm.complete_json.call_count, 1)
        coordinator.choose([], self.state, self.board, True)
        self.assertEqual(llm.complete_json.call_count, 1)
        self.board.expire(201)
        self.assertFalse(self.board.messages)

    def test_commander_cannot_invent_ids_or_leave_asset_conflicts(self):
        candidates, _ = self.prepare([proposal(), proposal('p2')])
        llm = Mock()
        for identifiers in (['unknown'], ['p1', 'p2'], ['p1', 'p1']):
            llm.complete_json.return_value = llm_result({'selected_ids': identifiers, 'directive': ''})
            with self.assertRaises(ValueError):
                Coordinator(llm).choose(candidates, self.state, self.board, False)

    def test_lossless_unit_views_and_decisive_facts(self):
        self.raw['friendly_units'] *= 80
        self.raw['enemy_units'] = [{**self.raw['friendly_units'][0], 'id': n + 500} for n in range(90)]
        self.raw['rts_control_points'] = [{'id': 'center', 'owner': 'crux', 'contested': True}]
        self.raw['irrelevant_map_blob'] = 'tile' * 20000
        state = state_for_swarm(self.raw)
        combat = role_view(state, 'combat')
        production = role_view(state, 'production')
        self.assertEqual(len(combat['friendly_units']['rows']), 80)
        self.assertEqual(len(combat['enemy_units']['rows']), 90)
        self.assertEqual(combat['rts_control_points'], self.raw['rts_control_points'])
        self.assertEqual(production['offensive_production']['factories'][0]['plans'][0]['item_cost_per_unit'], {'copper': 30})
        self.assertNotIn('rts_production_placement_options', combat)
        self.assertNotIn('enemy_units', production)
        self.assertLess(json_bytes(combat), json_bytes(self.raw))

    def test_malformed_role_output_does_not_partially_write_board(self):
        llm = Mock()
        llm.complete_json.return_value = llm_result({'phase': 'Current stage', 'proposals': [proposal().record()],
                                                     'messages': [{'kind': 'reply'}]})
        with self.assertRaises((ValueError, KeyError)):
            Roles(llm).propose('production', self.state, self.board)
        self.assertEqual(self.board.proposals, {})

    def test_full_runner_with_mocked_model_and_game_api(self):
        game = Mock()
        game.state.return_value = self.raw
        game.act.return_value = {'results': [{'index': 0, 'ok': True}, {'index': 1, 'ok': True}]}
        replies = [llm_result({'phase': 'Assess', 'proposals': [proposal('c1', 'combat', command()).record()], 'messages': []}),
                   llm_result({'phase': 'Assess', 'proposals': [proposal().record()], 'messages': []})]
        with TemporaryDirectory() as directory:
            config = replace(AgentConfig.from_env(), run_dir=Path(directory))
            with patch('mindustry_agent.swarm.runner.MindustryClient', return_value=game), \
                 patch('mindustry_agent.swarm.runner.OpenAICompatibleLlm') as model:
                model.return_value.complete_json.side_effect = replies
                path = run(config, once=True, dry_run=False, max_turns=1)
            records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(game.act.call_count, 1)
        turn = next(r for r in records if r['kind'] == 'turn')
        self.assertEqual(turn['errors'], [])
        self.assertEqual([m['role'] for m in turn['metrics']], ['combat', 'production'])
        self.assertTrue(turn['execution']['submitted'])
        self.assertEqual(turn['metrics'][0]['usage']['prompt_tokens'], 123)

    def test_server_acceptance_alone_cannot_form_persistent_case(self):
        case = VerifiedCase('case', 'match-a', {'tick': 100}, {'action': 'train'}, {'ok': True},
                            {}, {}, {}, ())
        with self.assertRaises(ValueError):
            case.validate()

    def test_placement_reference_is_bound_to_original_observation(self):
        self.state['rts_production_placement_options'] = {
            'columns': ['placement_option_id', 'x', 'y', 'compatible_structures'],
            'rows': [['production:0', 30, 30, ['test-factory']]],
        }
        requested = proposal(action={'type': 'place', 'block': 'test-factory',
                                     'placement_option_id': 'production:0'})
        llm = Mock()
        llm.complete_json.return_value = llm_result({
            'phase': 'Assess', 'proposals': [requested.record()], 'messages': [],
        })
        proposals, _ = Roles(llm).propose('production', self.state, self.board)
        self.state['rts_production_placement_options']['rows'][0][1:3] = [90, 90]
        candidates, rejected = prepare(proposals, self.raw, self.state, self.board)
        self.assertEqual(rejected, [])
        self.assertEqual(candidates[0].actions[0]['x'], 30)

    def test_one_bad_action_rejects_entire_proposal_before_submission(self):
        game = Mock()
        latest = deepcopy(self.raw)
        latest['rts_training_queues'] = [{'factory': {'x': 20, 'y': 20}, 'status': 'training'}]
        game.state.return_value = latest
        requested = proposal(actions=[train(10, 10, 1), train(20, 20, 1)])
        result = SwarmExecutor(game, self.board).submit([requested])
        self.assertEqual(result['actions'], [])
        game.act.assert_not_called()

    @patch('mindustry_agent.llm.request_json')
    def test_shared_transport_uses_one_configured_endpoint_and_custom_schema(self, request):
        request.return_value = {'choices': [{'message': {'content': '{"proposals":[],"phase":"Assess"}'}}],
                                'usage': {'prompt_tokens': 42}}
        model = OpenAICompatibleLlm(base_url='http://model.invalid/v1', api_key='test-key',
                                   model='chosen-by-operator', timeout_seconds=5, max_tokens=100,
                                   reasoning_effort='none', json_mode=True)
        result = model.complete_json('Role contract', {'role': 'production'})
        self.assertEqual(result.decision['proposals'], [])
        self.assertEqual(result.usage['prompt_tokens'], 42)
        self.assertEqual(request.call_args.args[0], 'http://model.invalid/v1/chat/completions')
        self.assertEqual(request.call_args.kwargs['payload']['model'], 'chosen-by-operator')
        self.assertEqual(request.call_args.kwargs['payload']['response_format'], {'type': 'json_object'})

    def test_report_distinguishes_measured_tokens_from_missing_usage(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'test.jsonl'
            rows = [{'kind': 'turn', 'llm_usage': {'prompt_tokens': 45000}, 'llm_latency_seconds': 1},
                    {'kind': 'turn', 'metrics': [{'role': 'combat', 'usage': {}, 'input_json_bytes': 900}]}]
            path.write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
            result = summarize([path])
        self.assertEqual(result['roles']['single']['mean_prompt_tokens'], 45000)
        self.assertIsNone(result['roles']['combat']['mean_prompt_tokens'])
        self.assertEqual(result['roles']['combat']['mean_input_json_bytes'], 900)


if __name__ == '__main__':
    unittest.main()
