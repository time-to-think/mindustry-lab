"""Schema/validator synchronization and bounded correction regression tests."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None

from test_swarm import fixture, proposal, command, llm_result, train
from mindustry_agent.action_contract import action_schema, action_shapes
from mindustry_agent.config import AgentConfig
from mindustry_agent.policy import validate_decision
from mindustry_agent.runner import preflight_rts_queue_actions
from mindustry_agent.swarm.contracts import ActionContractError, reservation_costs
from mindustry_agent.swarm.coordinator import prepare
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.proposals import Proposal, ROLE_ACTIONS
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.runner import SwarmExecutor, run
from mindustry_agent.swarm.schema import role_schema
from mindustry_agent.swarm.views import state_for_swarm, role_view


def api_fixture():
    raw = fixture()
    raw['schema_version'] = 2
    raw['map'] = {'name': 'synthetic-contract-test', 'width': 100, 'height': 100}
    raw['core']['items'] = {'copper': 12000, 'lead': 12000}
    raw['core']['health'] = raw['core']['max_health'] = 1000
    raw['core_defender'] = {'active': True, 'id': 90, 'task': 'idle'}
    raw['friendly_units'].append({'id': 2, 'type': 'other-unit', 'commandable': True, 'health': 100})
    raw['enemy_units'] = [{'id': 1001, 'type': 'hostile-unit', 'x': 80, 'y': 80, 'health': 100}]
    raw['rts_squads'] = [{'squad_id': 'observed', 'member_ids': [1], 'member_count': 1, 'mode': 'rally'}]
    raw['available_blocks'].extend([
        {'name': 'second-factory', 'cost': {'lead': 30}, 'affordable_now': True,
         'unit_plans': [{'unit': 'other-unit', 'item_cost': {'lead': 15},
                         'time_seconds': 6, 'unit_stats': {'health': 100}}]},
        {'name': 'test-reconstructor', 'cost': {'lead': 25}, 'affordable_now': True,
         'unit_upgrades': [{'from_unit': 'test-unit', 'to_unit': 'upgraded-unit',
                            'item_cost': {'lead': 40}, 'time_seconds': 5,
                            'from_stats': {'health': 100}, 'to_stats': {'health': 200}}]},
        {'name': 'observed-turret', 'category': 'turret', 'defense_kind': 'turret',
         'size': 1, 'cost': {'lead': 20}, 'affordable_now': True,
         'combat': {'ammunition': [{'resource_type': 'item', 'resource': 'copper'}]}},
    ])
    raw['buildings'].extend([{'block': 'test-reconstructor', 'x': 40, 'y': 20},
                              {'block': 'second-factory', 'x': 70, 'y': 20},
                              {'block': 'observed-turret', 'x': 25, 'y': 25}])
    raw['valid_placement_samples'] = {'test-factory': [{'x': 30, 'y': 30}]}
    raw['defense_analysis'] = {'approach_directions': [{
        'direction_id': 'test-direction',
        'valid_turret_placement_samples': {'observed-turret': [{'x': 28, 'y': 48}]},
    }]}
    return raw


def response(role, action):
    intents = []
    if action.get('type') == 'command_units' and 'target_x' in action and 'target_y' in action:
        intents = [{'action_index': 0, 'target_kind': 'tactical', 'target_id': 'tactical_coordinate',
                    'purpose': 'maneuver', 'route_id': 'unknown', 'feasibility_rationale': 'Test-model maneuver with observed units'}]
    return {'phase': 'Current evidence', 'no_action_reason': '',
            'match_state': {'playing': True, 'paused': False, 'game_over': False},
            'no_action': {'code': 'acting', 'evidence_refs': ['available_action_types']},
            'proposals': [{'role': role, 'proposal_id': 'unique-' + role,
                           'observed_tick': 100, 'expires_tick': 7300,
                           'goal': 'Observed current objective', 'evidence': ['Current state evidence'],
                           'required_resources': {}, 'required_unit_ids': [], 'actions': [action],
                           'preconditions': [], 'depends_on': [], 'exclusive_keys': [], 'command_intents': intents}], 'messages': []}


@unittest.skipUnless(Draft202012Validator, 'Install the test extra: pip install ".[test]"')
class ActionSchemaTest(unittest.TestCase):
    def setUp(self):
        self.raw = api_fixture()
        self.state = state_for_swarm(self.raw)

    def validator(self, role):
        schema, _ = role_schema(role, self.state, Scratchpad('match-a'))
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema['properties']['proposals']['items']['properties']['actions']['items'])

    def test_combat_rejects_production_and_unknown_actions(self):
        validator = self.validator('combat')
        for invalid in (train(), {'type': 'place_turret', 'turret_type': 'cyclone', 'x': 28, 'y': 48},
                        {'type': 'place', 'block': 'observed-turret', 'x': 28, 'y': 48}):
            self.assertFalse(validator.is_valid(invalid))

    def test_production_rejects_place_turret_and_combat_actions(self):
        validator = self.validator('production')
        self.assertFalse(validator.is_valid({'type': 'place_turret', 'turret_type': 'cyclone', 'x': 28, 'y': 48}))
        self.assertFalse(validator.is_valid(command()))
        self.assertFalse(validator.is_valid({'type': 'command_core_unit', 'mode': 'idle'}))

    def test_actual_place_turret_uses_place_block_rotation_coordinates(self):
        action = {'type': 'place', 'block': 'observed-turret', 'x': 28, 'y': 48, 'rotation': 0}
        self.assertTrue(self.validator('production').is_valid(action))
        parsed = Proposal.parse(response('production', action)['proposals'][0], 'production', 100)
        executable, skipped = preflight_rts_queue_actions(self.state, parsed.actions)
        self.assertEqual(skipped, [])
        self.assertEqual(executable, parsed.actions)

    def test_production_reference_form_uses_a_real_compatible_option(self):
        options = self.state['rts_production_placement_options']
        option_id = dict(zip(options['columns'], options['rows'][0]))['placement_option_id']
        action = {'type': 'place', 'block': 'test-factory', 'placement_option_id': option_id, 'rotation': 0}
        self.assertTrue(self.validator('production').is_valid(action))
        normalized = validate_decision({'actions': [action]})['actions']
        executable, skipped = preflight_rts_queue_actions(self.state, normalized)
        self.assertEqual(skipped, [])
        self.assertEqual((executable[0]['x'], executable[0]['y']), (30, 30))
        self.assertFalse(self.validator('production').is_valid({**action, 'placement_option_id': 'invented-option'}))

    def test_correct_command_units_validates_policy_and_preflight(self):
        action = command()
        self.assertTrue(self.validator('combat').is_valid(action))
        normalized = validate_decision({'actions': [action]})['actions']
        self.assertEqual(preflight_rts_queue_actions(self.state, normalized)[1], [])

    def test_facilities_units_and_upgrade_pairs_are_linked_not_independent_enums(self):
        production = self.validator('production')
        self.assertTrue(production.is_valid({'type': 'train_units', 'facility_id': 'factory:10:10',
                                              'unit': 'test-unit', 'count': 1}))
        for changes in ({'facility_id': 'factory:999:999'}, {'unit': 'invented-unit'}):
            self.assertFalse(production.is_valid({'type': 'train_units', 'facility_id': 'factory:10:10',
                                                  'unit': 'test-unit', 'count': 1, **changes}))
        upgrade = {'type': 'upgrade_units', 'facility_id': 'reconstructor:40:20',
                   'from_unit': 'test-unit', 'to_unit': 'upgraded-unit', 'count': 1}
        self.assertTrue(production.is_valid(upgrade))
        self.assertFalse(production.is_valid({**upgrade, 'to_unit': 'invented-upgrade'}))
        self.assertFalse(production.is_valid({**upgrade, 'facility_id': 'factory:10:10'}))
        self.assertTrue(production.is_valid({'type': 'train_units', 'facility_id': 'factory:70:20',
                                             'unit': 'other-unit', 'count': 1}))
        self.assertFalse(production.is_valid({'type': 'train_units', 'facility_id': 'factory:70:20',
                                              'unit': 'test-unit', 'count': 1}))

    def test_live_unit_ids_and_enemy_target_ids_are_grounded(self):
        validator = self.validator('combat')
        self.assertFalse(validator.is_valid({**command(), 'unit_ids': [999]}))
        self.assertFalse(validator.is_valid({**command(), 'mode': 'attack', 'target_unit_id': 999}))
        self.assertTrue(validator.is_valid({**command(), 'mode': 'attack', 'target_unit_id': 1001}))
        self.assertFalse(validator.is_valid({**command(), 'unit': 'other-unit', 'unit_ids': [1]}))

    def test_missing_fields_wrong_types_and_fake_fields_cannot_pass(self):
        for role, action in (('production', train()), ('combat', command()),
                              ('production', {'type': 'place', 'block': 'observed-turret', 'x': 28, 'y': 48})):
            validator = self.validator(role)
            self.assertFalse(validator.is_valid({k: v for k, v in action.items() if k != 'type'}))
            self.assertFalse(validator.is_valid({**action, 'made_up_field': 'value'}))
        self.assertFalse(self.validator('production').is_valid({**train(), 'count': '2'}))
        self.assertFalse(self.validator('combat').is_valid({**command(), 'unit_ids': ['1']}))
        self.assertFalse(self.validator('production').is_valid({'type': 'train_units', 'unit': 'test-unit', 'count': 1}))

    def test_inventory_copy_is_not_accepted_by_structured_proposal_schema(self):
        schema, _ = role_schema('production', self.state, Scratchpad('match-a'))
        raw = response('production', train())
        self.assertTrue(Draft202012Validator(schema).is_valid(raw))
        raw['proposals'][0]['required_resources'] = {'copper': 12000}
        self.assertFalse(Draft202012Validator(schema).is_valid(raw))

    def test_all_canonical_api_branches_and_fields_stay_accepted_by_policy(self):
        kinds = ROLE_ACTIONS['production'] | ROLE_ACTIONS['combat']
        # Every schema branch is instantiated with all fields, then optional fields
        # are removed one at a time. This catches API-required/optional drift.
        values = {'x': 10, 'y': 20, 'block': 'arbitrary-block', 'placement_option_id': 'observed-option',
                  'facility_id': 'observed-facility', 'unit': 'arbitrary-unit', 'count': 1,
                  'rally_x': 30, 'rally_y': 40, 'rally_radius': 4, 'squad_id': 'new_squad',
                  'from_unit': 'input-unit', 'to_unit': 'output-unit', 'max_units': 1,
                  'engagement_radius': 14, 'unit_ids': [1], 'target_unit_id': 2,
                  'target_x': 50, 'target_y': 60, 'target_radius': 2, 'rotation': 0,
                  'resource': 'resource', 'ammo': 'resource', 'max_items': 1,
                  'reserve_copper': 0, 'below_fraction': 0.5}
        for kind in kinds:
            for branch in action_shapes(kind):
                Draft202012Validator.check_schema(branch)
                action = {key: spec['const'] if 'const' in spec else values[key]
                          for key, spec in branch['properties'].items()}
                variants = [action] + [{k: v for k, v in action.items() if k != optional}
                                       for optional in action.keys() - set(branch['required'])]
                for sample in variants:
                    with self.subTest(kind=kind, sample=sample):
                        self.assertTrue(Draft202012Validator(branch).is_valid(sample))
                        accepted = validate_decision({'actions': [sample]})['actions'][0]
                        for key, value in sample.items():
                            self.assertEqual(accepted[key], value)
                        self.assertTrue(Draft202012Validator(action_schema([kind])).is_valid(accepted))
                for key, spec in branch['properties'].items():
                    if 'minimum' in spec:
                        for edge in (spec['minimum'], spec['maximum']):
                            boundary = {**action, key: edge}
                            self.assertEqual(validate_decision({'actions': [boundary]})['actions'][0][key], edge)


class CorrectionAndReservationTest(unittest.TestCase):
    def setUp(self):
        self.raw = api_fixture()
        self.state = state_for_swarm(self.raw)

    def test_unknown_facility_is_rejected_before_any_server_submission(self):
        game = Mock()
        game.state.return_value = self.raw
        result = SwarmExecutor(game, Scratchpad('match-a')).submit([
            proposal(action={'type': 'train_units', 'facility_id': 'factory:999:999',
                             'unit': 'test-unit', 'count': 1})])
        self.assertFalse(result['submitted'])
        self.assertTrue(result['rejected'])
        game.act.assert_not_called()

    def test_unit_lost_since_observation_is_rejected_before_submission(self):
        game = Mock()
        latest = deepcopy(self.raw)
        latest['friendly_units'] = [u for u in latest['friendly_units'] if u['id'] != 1]
        latest['tick'] = 101
        game.state.return_value = latest
        result = SwarmExecutor(game, Scratchpad('match-a')).submit([proposal('combat-request', 'combat', command())])
        self.assertFalse(result['submitted'])
        self.assertTrue(result['rejected'])
        game.act.assert_not_called()

    def test_one_correction_can_recover_without_resending_raw_state(self):
        bad = response('combat', train())
        good = response('combat', command())
        model = Mock()
        model.complete_json.side_effect = [llm_result(bad), llm_result(good)]
        roles = Roles(model, structured=True)
        proposals, _ = roles.propose('combat', self.state, Scratchpad('match-a'))
        self.assertEqual(len(proposals), 1)
        self.assertEqual(model.complete_json.call_count, 2)
        self.assertEqual([m['valid'] for m in roles.metrics], [False, True])
        repair = model.complete_json.call_args.args[1]
        self.assertIn('validation_error', repair)
        self.assertNotIn('current_state', repair)
        self.assertNotIn('scratchpad', repair)
        self.assertNotIn('historical_cases', repair)
        permitted = repair['allowed_action_contract']['allowed_action_types']
        self.assertEqual(set(permitted), ROLE_ACTIONS['combat'])

    def test_missing_action_fields_and_absent_unit_or_facility_refs_receive_one_correction(self):
        invalids = [
            ('production', {'type': 'place_turret', 'turret_type': 'cyclone', 'x': 28, 'y': 48}),
            ('production', {'type': 'train_units', 'facility_id': 'factory:10:10', 'count': 1}),
            ('production', {'type': 'train_units', 'facility_id': 'factory:999:999', 'unit': 'test-unit', 'count': 1}),
            ('combat', {**command(), 'unit_ids': [999]}),
        ]
        for role, action in invalids:
            with self.subTest(role=role, action=action):
                model = Mock()
                model.complete_json.side_effect = [llm_result(response(role, action)),
                                                   llm_result(response(role, command() if role == 'combat' else train()))]
                self.assertEqual(len(Roles(model).propose(role, self.state, Scratchpad('match-a'))[0]), 1)
                self.assertEqual(model.complete_json.call_count, 2)

    def test_second_failure_is_logged_and_never_causes_a_third_request(self):
        model = Mock()
        model.complete_json.return_value = llm_result(response('combat', train()))
        board = Scratchpad('match-a')
        with self.assertRaisesRegex(ActionContractError, 'one retry'):
            Roles(model, structured=True).propose('combat', self.state, board)
        self.assertEqual(model.complete_json.call_count, 2)
        self.assertEqual(board.proposals, {})
        self.assertEqual(len([o for o in board.outcomes if o['kind'] == 'role_validation_error']), 2)

    def test_failed_corrections_log_runner_errors_without_game_commands(self):
        game, model = Mock(), Mock()
        game.state.return_value = self.raw
        def invalid(system, context, **kwargs):
            role = context['role']
            action = train() if role == 'combat' else {'type': 'place_turret', 'x': 28, 'y': 48}
            return llm_result(response(role, action))
        model.complete_json.side_effect = invalid
        with TemporaryDirectory() as directory:
            config = replace(AgentConfig.from_env(), run_dir=Path(directory))
            with patch('mindustry_agent.swarm.runner.MindustryClient', return_value=game), \
                 patch('mindustry_agent.swarm.runner.OpenAICompatibleLlm', return_value=model):
                path = run(config, once=True, dry_run=True, max_turns=1, structured_output=True)
            turn = next(json.loads(line) for line in path.read_text().splitlines() if json.loads(line)['kind'] == 'turn')
        self.assertEqual(model.complete_json.call_count, 4)
        self.assertEqual(len(turn['errors']), 2)
        self.assertEqual(turn['proposals'], [])
        self.assertEqual(len(turn['metrics']), 4)
        self.assertTrue(all(not m['valid'] for m in turn['metrics']))
        game.act.assert_not_called()

    def test_reservations_are_computed_from_cost_times_count_not_inventory(self):
        raw = response('production', train(count=2))
        raw['proposals'][0]['required_resources'] = {'copper': 12000, 'lead': 12000}
        model = Mock()
        model.complete_json.return_value = llm_result(raw)
        proposals, _ = Roles(model).propose('production', self.state, Scratchpad('match-a'))
        self.assertEqual(proposals[0].required_resources, {'copper': 60})
        candidates, rejected = prepare(proposals, self.raw, self.state, Scratchpad('match-a'))
        self.assertEqual(rejected, [])
        self.assertEqual(candidates[0].resources, {'copper': 60})
        self.assertEqual(self.state['core']['items']['copper'], 12000)
        self.assertEqual(model.complete_json.call_count, 1)

    def test_executor_does_not_trust_forged_full_inventory_reservations(self):
        forged = proposal(required_resources={'copper': 12000}, action=train(count=1))
        candidates, rejected = prepare([forged], self.raw, self.state, Scratchpad('match-a'))
        self.assertEqual(rejected, [])
        self.assertEqual(candidates[0].resources, {'copper': 30})

    def test_all_exposed_cost_sources_use_server_values(self):
        actions = [{'type': 'place', 'block': 'observed-turret', 'x': 28, 'y': 48},
                   {'type': 'upgrade_units', 'facility_id': 'reconstructor:40:20',
                    'from_unit': 'test-unit', 'to_unit': 'upgraded-unit', 'count': 1},
                   {'type': 'resupply_turrets', 'ammo': 'copper', 'max_items': 17,
                    'reserve_copper': 0, 'below_fraction': 0.5}]
        self.assertEqual(reservation_costs(actions, self.state), {'lead': 60, 'copper': 17})
        self.assertEqual(reservation_costs([command()], self.state), {})

    def test_empty_model_wait_is_distinct_from_unobserved_options_and_validation_failure(self):
        empty = {'phase': 'Assess', 'no_action_reason': 'Wait for the already paid queue',
                 'proposals': [], 'messages': []}
        model = Mock()
        model.complete_json.return_value = llm_result(empty)
        roles = Roles(model)
        roles.propose('production', self.state, Scratchpad('match-a'))
        self.assertEqual(roles.metrics[-1]['disposition'], 'unjustified_no_action')
        self.assertFalse(roles.metrics[-1]['authority_check']['valid'])
        no_units = deepcopy(self.state)
        no_units.update(friendly_units=[], rts_squads=[], core_defender={})
        roles.propose('combat', no_units, Scratchpad('match-a'))
        self.assertEqual(roles.metrics[-1]['disposition'], 'no_observed_action_options')
        self.assertTrue(roles.metrics[-1]['valid'])

    def test_role_view_does_not_present_fake_api_example_ids_as_observed_choices(self):
        self.assertNotIn('shape', role_view(self.state, 'production')['action_contract'])
        self.assertIn('shape', self.state['action_contract'])


if __name__ == '__main__':
    unittest.main()
