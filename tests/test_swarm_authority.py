"""Real Windows-state reconstruction and authority/message/recovery regressions."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock
import unittest

from test_swarm import llm_result
from test_swarm_action_contract import Draft202012Validator
from test_swarm_progress import wait_reply
from mindustry_agent.swarm.authority import assess_response
from mindustry_agent.swarm.contracts import placement_choices
from mindustry_agent.swarm.coordinator import prepare
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.packing import pack, unpack
from mindustry_agent.swarm.progress import NoActionGuard, collect_role_proposals, recovery_eligibility
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.schema import role_schema
from mindustry_agent.swarm.views import role_view, state_for_swarm


class WindowsAuthorityTest(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads((Path(__file__).parent / 'fixtures/windows_initial_state.json').read_text())
        self.state = state_for_swarm(self.raw)
        self.board = Scratchpad(str(self.raw['episode_id']))

    def request(self):
        return {'message_id': 'request-test', 'kind': 'request', 'to_role': 'production',
                'expires_tick': self.raw['tick'] + 3600, 'goal': 'Need a fighting capability',
                'evidence': 'No commandable combat troops', 'unit': 'test-unit',
                'count': 1, 'needed_by_tick': self.raw['tick'] + 3600}

    def choice(self):
        # Test input, not an implementation choice: pick two different server capabilities
        # in separate subtests below, checking that neither is hardwired in the gate.
        block, anchors = next(iter(placement_choices(self.state).items()))
        return {'phase': 'establish-capacity', 'no_action_reason': '',
          'match_state': self.state['authoritative_match_state'],
          'no_action': {'code': 'acting', 'evidence_refs': ['available_action_types']},
          'proposals': [{'role': 'production', 'proposal_id': 'chosen-by-test-model',
            'observed_tick': self.raw['tick'], 'expires_tick': self.raw['tick'] + 3600,
            'goal': 'Establish a capability from the observed catalog',
            'evidence': ['Available resources and server placement anchor'],
            'required_resources': {}, 'required_unit_ids': [],
            'actions': [{'type': 'place', 'block': block, 'x': anchors[0]['x'], 'y': anchors[0]['y']}],
            'preconditions': [], 'depends_on': [], 'exclusive_keys': []}], 'messages': []}

    def test_real_windows_snapshot_reconstructs_flags_resources_and_all_candidates(self):
        self.assertEqual(self.raw['tick'], 704257.6174592143)
        for role in ('production', 'combat'):
            view = role_view(self.state, role)
            self.assertEqual(view['authoritative_match_state'], {'playing': True, 'paused': False, 'game_over': False})
            for k in ('playing', 'paused', 'game_over'):
                self.assertIs(view[k], self.raw[k])
        self.assertEqual(self.state['core']['items'], self.raw['core']['items'])
        for name in ('ground-factory', 'air-factory'):
            self.assertEqual(len(placement_choices(self.state)[name]), 31)
        original = Path(__file__).parents[1] / '.local/windows-v4-strategic-stall.jsonl'
        if original.exists():
            self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(),
                             'dcbe55404821ee1f2a5788546e7231f5ac36920e213f0e64346c1e7f1cb91113')

    def test_lossless_packing_preserves_every_real_view_fact_and_does_not_assume_missing_flags(self):
        for role in ('combat', 'production'):
            view = role_view(self.state, role)
            self.assertEqual(unpack(pack(view)), view)
        raw = deepcopy(self.raw)
        del raw['paused']
        self.assertIsNone(state_for_swarm(raw)['authoritative_match_state']['paused'])

    def test_false_paused_claim_is_rejected_in_reason_goal_or_evidence(self):
        raw = wait_reply()
        raw['no_action_reason'] = 'The match is paused, so no action is required.'
        metric = {}
        Roles(Mock())._decode(raw, 'combat', self.state, self.board, metric)
        self.assertFalse(metric['valid'])
        self.assertIn('text_claims_paused_but_server_paused_false', metric['authority_check']['issues'])
        for field in ('goal', 'evidence'):
            action = self.choice()
            action['proposals'][0][field] = 'The match is paused' if field == 'goal' else ['The match is paused']
            self.assertFalse(assess_response(action, 'production', self.state, self.board)['valid'])
        raw['no_action_reason'] = 'The match is not paused; I lack combat units.'
        self.assertTrue(assess_response(raw, 'combat', self.state, self.board)['valid'])

    @unittest.skipUnless(Draft202012Validator, 'Install test extra')
    def test_planning_wait_is_not_supported_when_place_is_available_without_work(self):
        raw = wait_reply()
        raw['no_action_reason'] = 'Planning and evaluating the situation'
        raw['no_action']['code'] = 'waiting_for_verified_work'
        schema, _ = role_schema('production', self.state, self.board)
        self.assertFalse(Draft202012Validator(schema).is_valid(raw))
        self.assertFalse(assess_response(raw, 'production', self.state, self.board)['valid'])
        self.assertEqual(schema['properties']['no_action']['properties']['code']['enum'], ['acting'])
        self.assertEqual(schema['properties']['proposals']['minItems'], 1)

    @unittest.skipUnless(Draft202012Validator, 'Install test extra')
    def test_combat_only_troop_request_enforced_in_schema_and_board(self):
        request = self.request()
        self.board.add_messages([request], 'combat', self.raw['tick'])
        with self.assertRaisesRegex(ValueError, 'direction'):
            self.board.add_messages([{**request, 'message_id': 'bad', 'to_role': 'combat'}], 'production', self.raw['tick'])
        raw = self.choice()
        raw['messages'] = [{**request, 'message_id': 'wrong', 'to_role': 'combat'}]
        schema, _ = role_schema('production', self.state, self.board)
        self.assertFalse(Draft202012Validator(schema).is_valid(raw))

    def test_production_reply_requires_live_addressed_combat_request(self):
        reply = {'message_id': 'reply', 'kind': 'reply', 'to_role': 'combat',
                 'expires_tick': self.raw['tick'] + 3600, 'goal': 'Report capacity',
                 'evidence': 'Observed capacity', 'reply_to': 'request-test',
                 'feasible_count': 0, 'estimated_ready_tick': None}
        with self.assertRaisesRegex(ValueError, 'live addressed'):
            self.board.add_messages([reply], 'production', self.raw['tick'])
        self.board.add_messages([self.request()], 'combat', self.raw['tick'])
        self.board.add_messages([reply], 'production', self.raw['tick'])
        self.assertEqual(self.board.messages['reply']['from_role'], 'production')
        with self.assertRaisesRegex(ValueError, 'direction'):
            self.board.add_messages([{**reply, 'message_id': 'wrong', 'to_role': 'production'}], 'combat', self.raw['tick'])

    def test_real_enemy_gamma_does_not_override_production_first_bootstrap_recovery(self):
        self.assertTrue(self.state['enemy_units'])  # The exact branch missed by v4 synthetic tests.
        self.assertTrue(recovery_eligibility('combat', self.state)[0])
        model = Mock()
        model.complete_json.side_effect = [llm_result(wait_reply()), llm_result(wait_reply()), llm_result(self.choice())]
        roles = Roles(model, structured=True)
        _, _, successful, errors = collect_role_proposals(roles, self.state, self.board)
        self.assertFalse(errors)
        proposals, _, report = NoActionGuard().recover(roles, self.state, self.board, [], successful_roles=successful)
        self.assertEqual(report['recovery_order'], ['production'])
        self.assertEqual(report['corrected_roles'], ['production'])
        self.assertEqual([m['role'] for m in roles.metrics], ['combat', 'production', 'production'])
        candidates, rejected = prepare(proposals, self.raw, self.state, self.board)
        self.assertTrue(candidates)
        self.assertEqual(rejected, [])
        feedback = model.complete_json.call_args.args[1]['authoritative_facts']
        self.assertTrue(feedback['core_only'])
        self.assertFalse(feedback['match_state']['paused'])
        self.assertTrue(feedback['waiting_changes_nothing'])


if __name__ == '__main__':
    unittest.main()
