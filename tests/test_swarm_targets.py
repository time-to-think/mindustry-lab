"""Bounded lifetime, authoritative target compilation and conflict-only merging."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock
import unittest

from test_swarm import llm_result
from test_swarm_action_contract import api_fixture, response, Draft202012Validator
from mindustry_agent.swarm.contracts import ActionContractError
from mindustry_agent.swarm.coordinator import prepare, Coordinator
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.proposals import Proposal
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.runner import SwarmExecutor
from mindustry_agent.swarm.schema import role_schema
from mindustry_agent.swarm.targets import target_catalog
from mindustry_agent.swarm.views import state_for_swarm


def combat_reply():
    raw = response('combat', {'type': 'command_units', 'unit': 'test-unit', 'mode': 'attack', 'max_units': 1})
    p = raw['proposals'][0]
    p['goal'] = 'Attack the enemy core'
    p['evidence'] = ['The enemy core is located at (139, 40)']
    p['command_intents'] = [{'action_index': 0, 'target_kind': 'semantic', 'target_id': 'enemy_core',
                            'purpose': 'core_destroy', 'route_id': 'unknown',
                            'feasibility_rationale': 'Test-model hypothesis comparing a small force and the observed target; no proven victory claim.'}]
    return raw


class TargetsTest(unittest.TestCase):
    def setUp(self):
        self.raw = api_fixture()
        self.raw['map']['width'] = 180
        self.raw['enemy_teams'] = [{'team': {'name': 'crux'}, 'core': {'x': 139, 'y': 40, 'health': 6000}}]
        self.board = Scratchpad('match-a')
        self.state = state_for_swarm(self.raw)

    def role(self, role, reply):
        model = Mock()
        model.complete_json.return_value = llm_result(reply)
        roles = Roles(model, structured=True)
        proposals, _ = roles.propose(role, self.state, self.board)
        return proposals, roles

    def compatible(self):
        c, _ = self.role('combat', combat_reply())
        p, _ = self.role('production', response('production', {'type': 'train_units', 'unit': 'test-unit', 'count': 1, 'x': 10, 'y': 10}))
        return c + p

    def test_90_seconds_sequential_delay_does_not_expire_first_proposal_and_one_batch(self):
        proposals = self.compatible()
        self.assertEqual(proposals[0].observed_tick, 100)
        self.assertEqual(proposals[0].expires_tick, 7300)
        with self.assertRaises(ValueError):
            Proposal.parse({**proposals[0].record(), 'expires_tick': 7301}, 'combat', 100)
        self.raw['tick'] += 90 * 60
        current = state_for_swarm(self.raw)
        candidates, rejected = prepare(proposals, self.raw, current, self.board)
        self.assertFalse(rejected)
        model = Mock()
        selected = Coordinator(model).choose(candidates, current, self.board, phase_changed=True)
        model.complete_json.assert_not_called()
        game = Mock()
        game.state.return_value = self.raw
        game.act.return_value = {'results': [{'index': i, 'ok': True} for i in range(2)]}
        execution = SwarmExecutor(game, self.board).submit(selected)
        self.assertEqual(len(execution['actions']), 2)
        self.assertFalse(execution['rejected'])
        self.assertEqual(game.act.call_count, 1)
        self.assertEqual(len(game.act.call_args.args[1]), 2)

    def test_dead_original_unit_is_rejected_even_if_same_type_replacement_exists(self):
        proposals, _ = self.role('combat', combat_reply())
        self.assertIn(1, proposals[0].required_unit_ids)
        self.raw['friendly_units'] = [u for u in self.raw['friendly_units'] if u['id'] != 1]
        self.raw['friendly_units'].append({'id': 99, 'type': 'test-unit', 'commandable': True, 'health': 100})
        self.raw['tick'] += 5400
        game = Mock()
        game.state.return_value = self.raw
        result = SwarmExecutor(game, self.board).submit(proposals, dry_run=True)
        self.assertFalse(result['actions'])
        self.assertEqual(result['rejected'][0]['reason'], 'required_unit_missing')
        game.act.assert_not_called()

    def test_target_changed_or_destroyed_is_rejected_despite_long_ttl(self):
        proposals, _ = self.role('combat', combat_reply())
        for core in ({'x': 140, 'y': 40, 'health': 6000}, {'x': 139, 'y': 40, 'health': 0}):
            self.raw['enemy_teams'][0]['core'] = core
            self.raw['tick'] = 5500
            candidates, rejected = prepare(proposals, self.raw, state_for_swarm(self.raw), self.board)
            self.assertFalse(candidates)
            self.assertEqual(rejected[0]['reason'], 'semantic_target_changed_or_missing')

    @unittest.skipUnless(Draft202012Validator, 'Install optional test extra')
    def test_semantic_schema_omits_coordinate_retyping_and_compiles_real_api(self):
        reply = combat_reply()
        schema, _ = role_schema('combat', self.state, self.board)
        self.assertTrue(Draft202012Validator(schema).is_valid(reply))
        proposals, roles = self.role('combat', reply)
        action = proposals[0].actions[0]
        self.assertEqual((action['target_x'], action['target_y']), (139, 40))
        self.assertNotIn('target_id', action)  # Existing game API only.
        self.assertNotIn('target_x', reply['proposals'][0]['actions'][0])
        assessment = roles.metrics[0]['combat_assessments'][0]
        self.assertEqual(assessment['eligible_count'], 1)
        self.assertTrue(assessment['intent']['feasibility_rationale'])
        malformed = proposals[0].record()
        malformed['command_intents'][0]['action_index'] = 1
        with self.assertRaises(ValueError):
            Proposal.parse(malformed, 'combat', 100)

    def test_wrong_coordinates_or_evidence_receive_exactly_one_correction(self):
        for location in ('action', 'evidence'):
            bad = combat_reply()
            if location == 'action':
                bad['proposals'][0]['actions'][0].update(target_x=13, target_y=40)
            else:
                bad['proposals'][0]['evidence'] = ['The enemy core is located at (13, 40)']
            model = Mock()
            model.complete_json.side_effect = [llm_result(bad), llm_result(combat_reply())]
            roles = Roles(model, structured=True)
            self.board = Scratchpad('match-a')
            proposals, _ = roles.propose('combat', self.state, self.board)
            self.assertEqual(model.complete_json.call_count, 2)
            self.assertIn('mismatch', roles.metrics[0]['validation_error'])
            self.assertEqual(proposals[0].actions[0]['target_x'], 139)

    def test_legacy_core_attack_with_opposite_coordinates_cannot_bypass_executor(self):
        raw = combat_reply()['proposals'][0]
        raw['command_intents'] = []
        raw['actions'][0].update(target_x=13, target_y=40)
        p = Proposal.parse(raw, 'combat', 100)
        candidates, rejected = prepare([p], self.raw, self.state, self.board)
        self.assertFalse(candidates)
        self.assertIn('goal_action_target_mismatch', rejected[0]['reason'])

    def test_real_conflict_calls_commander_but_compatible_actions_and_phase_do_not(self):
        candidates, rejected = prepare(self.compatible(), self.raw, self.state, self.board)
        self.assertFalse(rejected)
        model = Mock()
        coordinator = Coordinator(model)
        self.assertEqual(len(coordinator.choose(candidates, self.state, self.board, True)), 2)
        self.assertTrue(coordinator.last_decision['phase_change_only_ignored'])
        model.complete_json.assert_not_called()
        # Two proposals now demand the same observed factory.
        raw = response('production', {'type': 'train_units', 'unit': 'test-unit', 'count': 1, 'x': 10, 'y': 10})
        raw['proposals'][0]['proposal_id'] = 'competing-production'
        extra, _ = self.role('production', raw)
        conflict_candidates, _ = prepare([candidates[1].proposal, *extra], self.raw, self.state, self.board)
        model.complete_json.return_value = llm_result({'selected_ids': [extra[0].proposal_id], 'directive': 'Resolve actual facility contention'})
        self.assertEqual(len(coordinator.choose(conflict_candidates, self.state, self.board, False)), 1)
        self.assertEqual(model.complete_json.call_count, 1)
        self.assertIn('exclusive_assets_or_strategy', coordinator.last_decision['reasons'])

    def test_actual_recorded_target_id_and_busy_factory_facts_are_preserved(self):
        raw = json.loads((Path(__file__).parent / 'fixtures/windows_turn2_state.json').read_text())
        state = state_for_swarm(raw)
        self.assertEqual((target_catalog(state)['enemy_core']['x'], target_catalog(state)['enemy_core']['y']), (139, 40))
        self.assertEqual({p['target_id'] for p in target_catalog(state).values()},
                         {'enemy_core', 'north_industry', 'center_technology', 'south_advanced'})
        self.assertTrue(any(q.get('status') == 'training' for q in state['rts_training_queues']))

    def test_candidate_review_is_explicit_and_does_not_change_live_waiting_or_state(self):
        raw = json.loads((Path(__file__).parent / 'fixtures/windows_turn2_state.json').read_text())
        original = deepcopy(raw)
        state = state_for_swarm(raw)
        board = Scratchpad(str(raw['episode_id']))
        normal, _ = role_schema('combat', state, board)
        diagnostic, contract = role_schema('combat', state, board, candidate_review=True)
        self.assertIn('waiting_for_verified_work', normal['properties']['no_action']['properties']['code']['enum'])
        self.assertEqual(diagnostic['properties']['no_action']['properties']['code']['enum'], ['acting'])
        self.assertEqual(diagnostic['properties']['proposals']['minItems'], 1)
        self.assertEqual(diagnostic['properties']['proposals']['maxItems'], 1)
        self.assertEqual({t['target_id'] for t in contract['semantic_targets']}, set(target_catalog(state)))
        self.assertEqual(raw, original)

    def test_tactical_maneuver_keeps_model_coordinate_and_rejects_false_core_label(self):
        reply = combat_reply()
        p = reply['proposals'][0]
        p['goal'], p['evidence'] = 'Maneuver to a tactical position', ['Current terrain observation']
        p['actions'][0].update(target_x=13, target_y=40)
        p['command_intents'][0].update(target_kind='tactical', target_id='tactical_coordinate', purpose='maneuver')
        proposals, _ = self.role('combat', reply)
        self.assertEqual(proposals[0].actions[0]['target_x'], 13)
        reply['proposals'][0]['goal'] = 'Attack the enemy core'
        with self.assertRaises(ActionContractError):
            self.role('combat', reply)


if __name__ == '__main__':
    unittest.main()
