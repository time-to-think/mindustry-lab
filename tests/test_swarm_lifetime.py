"""Technical lifetime, focused recovery, semantics and final Dry-run outcome."""
from copy import deepcopy
from unittest.mock import Mock
import unittest

from test_swarm import llm_result
from test_swarm_action_contract import api_fixture, response, Draft202012Validator
from test_swarm_progress import initial_state, wait_reply
from mindustry_agent.swarm.coordinator import prepare
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.outcome import execution_summary
from mindustry_agent.swarm.progress import NoActionGuard, collect_role_proposals
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.runner import SwarmExecutor
from mindustry_agent.swarm.schema import role_schema
from mindustry_agent.swarm.views import state_for_swarm


class LifetimeTest(unittest.TestCase):
    def setUp(self):
        self.raw = initial_state()
        self.board = Scratchpad('match-a')
        self.action = {'type': 'place', 'block': 'test-factory', 'x': 30, 'y': 30}

    def generated(self, raw=None, reply=None):
        raw = raw or self.raw
        model = Mock()
        model.complete_json.return_value = llm_result(reply or response('production', self.action))
        roles = Roles(model, structured=True)
        proposals, _ = roles.propose('production', state_for_swarm(raw), self.board)
        return proposals, roles

    @unittest.skipUnless(Draft202012Validator, 'Install optional test extra')
    def test_schema_has_only_runner_owned_7200_tick_expiry(self):
        schema, contract = role_schema('production', state_for_swarm(self.raw), self.board)
        self.assertEqual(contract['expiry_tick_choices'], [7300])
        raw = response('production', self.action)
        self.assertTrue(Draft202012Validator(schema).is_valid(raw))
        raw['proposals'][0]['expires_tick'] = 700
        self.assertFalse(Draft202012Validator(schema).is_valid(raw))

    def test_ticks_advance_during_inference_without_rewriting_observation(self):
        model = Mock()
        reply = response('production', self.action)
        reply['proposals'][0]['expires_tick'] = 700
        def infer(*args, **kwargs):
            self.raw['tick'] += 1020  # 17 seconds pass while the model runs.
            return llm_result(reply)
        model.complete_json.side_effect = infer
        roles = Roles(model, structured=False)
        proposals, _ = roles.propose('production', state_for_swarm(self.raw), self.board)
        self.assertEqual(proposals[0].observed_tick, 100)
        self.assertEqual(proposals[0].expires_tick, 7300)
        self.assertEqual(reply['proposals'][0]['expires_tick'], 700)  # raw evidence retained
        game = Mock()
        game.state.return_value = self.raw
        execution = SwarmExecutor(game, self.board).submit(proposals, dry_run=True)
        self.assertEqual(len(execution['actions']), 1)
        self.assertTrue(execution['latest_state_preflight_passed'])
        game.act.assert_not_called()

    def test_inference_longer_than_owned_ttl_still_expires(self):
        proposals, _ = self.generated()
        self.raw['tick'] = 7301
        game = Mock()
        game.state.return_value = self.raw
        execution = SwarmExecutor(game, self.board).submit(proposals, dry_run=True)
        self.assertEqual(execution['actions'], [])
        self.assertEqual(execution['rejected'][0]['reason'], 'proposal_expired_or_future')
        game.act.assert_not_called()

    def test_long_ttl_does_not_bypass_latest_state_preflight_or_episode(self):
        proposals, _ = self.generated()
        self.raw['tick'] = 1120
        self.raw['core']['items']['lead'] = 0
        game = Mock()
        game.state.return_value = self.raw
        execution = SwarmExecutor(game, self.board).submit(proposals, dry_run=True)
        self.assertFalse(execution['actions'])
        self.assertTrue(execution['rejected'])
        self.raw['episode_id'] = 'different-match'
        execution = SwarmExecutor(game, self.board).submit(proposals, dry_run=True)
        self.assertEqual(execution['reason'], 'episode_ended_or_not_playing')
        game.act.assert_not_called()

    def test_initial_stall_corrects_production_only_then_single_executor(self):
        model = Mock()
        model.complete_json.side_effect = [llm_result(wait_reply()), llm_result(wait_reply()),
                                           llm_result(response('production', self.action))]
        roles = Roles(model, structured=True)
        state = state_for_swarm(self.raw)
        _, _, successful, errors = collect_role_proposals(roles, state, self.board)
        self.assertFalse(errors)
        proposals, _, report = NoActionGuard().recover(roles, state, self.board, [], successful_roles=successful)
        self.assertEqual(report['corrected_roles'], ['production'])
        self.assertEqual(report['skipped_roles'][0]['role'], 'combat')
        self.assertEqual([m['role'] for m in roles.metrics], ['combat', 'production', 'production'])
        candidates, rejected = prepare(proposals, self.raw, state, self.board)
        selected = [c.proposal for c in candidates]
        game = Mock()
        game.state.return_value = self.raw
        execution = SwarmExecutor(game, self.board).submit(selected, dry_run=True)
        summary = execution_summary(proposals, selected, rejected, execution)
        self.assertTrue(summary['dry_run_success'])
        self.assertEqual(summary['executable_actions'], 1)
        game.act.assert_not_called()

    def test_duplicate_identical_preconditions_removed(self):
        reply = response('production', self.action)
        condition = {'path': ['core_defender', 'active'], 'op': 'eq', 'value': True}
        reply['proposals'][0]['preconditions'] = [condition, deepcopy(condition)]
        proposals, _ = self.generated(reply=reply)
        self.assertEqual(proposals[0].preconditions, [condition])
        self.assertEqual(len(reply['proposals'][0]['preconditions']), 2)

    def test_turret_for_unit_production_goal_is_warned_not_rewritten(self):
        raw = api_fixture()
        action = {'type': 'place', 'block': 'observed-turret', 'x': 28, 'y': 48}
        reply = response('production', action)
        reply['proposals'][0]['goal'] = 'Begin initial production of combat units'
        proposals, roles = self.generated(raw, reply)
        self.assertEqual(roles.metrics[0]['semantic_warnings'][0]['reason'], 'possible_goal_action_mismatch')
        self.assertEqual(proposals[0].actions[0]['block'], 'observed-turret')
        self.assertTrue(any(o['kind'] == 'proposal_semantic_warning' for o in self.board.outcomes))
        reply['proposals'][0]['proposal_id'] = 'different'
        reply['proposals'][0]['goal'] = 'Prepare core defense with observed turret coverage'
        _, roles = self.generated(raw, reply)
        self.assertEqual(roles.metrics[0]['semantic_warnings'], [])

    def test_dry_success_requires_selected_executable_latest_preflight(self):
        proposals, _ = self.generated()
        p = proposals[0]
        valid = {'owners': [p.proposal_id], 'actions': [self.action], 'dry_run': True,
                 'submitted': False, 'latest_state_preflight_passed': True, 'rejected': []}
        self.assertTrue(execution_summary(proposals, proposals, [], valid)['dry_run_success'])
        for field, value in (('actions', []), ('dry_run', False), ('submitted', True),
                             ('latest_state_preflight_passed', False), ('owners', [])):
            bad = {**valid, field: value}
            self.assertFalse(execution_summary(proposals, proposals, [], bad)['dry_run_success'], field)
        rejected = [{'proposal_id': p.proposal_id, 'reason': 'proposal_expired_or_future'}]
        self.assertFalse(execution_summary(proposals, proposals, rejected, valid)['dry_run_success'])
        self.assertFalse(execution_summary(proposals, [], [], valid)['dry_run_success'])


if __name__ == '__main__':
    unittest.main()
