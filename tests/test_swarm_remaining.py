from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import unittest
from unittest.mock import Mock, patch

from test_swarm import fixture, proposal, train, llm_result
from mindustry_agent.config import AgentConfig
from mindustry_agent.llm import OpenAICompatibleLlm
from mindustry_agent.http_client import HttpJsonError
from mindustry_agent.swarm.audit import audit_state
from mindustry_agent.swarm.benchmark import benchmark
from mindustry_agent.swarm.cases import SQLiteCaseMemory, cases_from_log, for_prompt
from mindustry_agent.swarm.coordinator import prepare
from mindustry_agent.swarm.fast_response import CoreEmergency, PollingLlm
from mindustry_agent.swarm.memory import Scratchpad
from mindustry_agent.swarm.roles import Roles
from mindustry_agent.swarm.report import summarize
from mindustry_agent.swarm.runner import SwarmExecutor, run
from mindustry_agent.swarm.views import state_for_swarm


def battlefield():
    state = fixture()
    state.update(schema_version=2, map={'name': 'arena', 'width': 100, 'height': 100})
    state['core']['health'] = 1000
    state['core_defender'] = {'id': 99, 'active': True, 'task': 'idle'}
    return state


def completed_log():
    before = battlefield()
    after = deepcopy(before)
    after['tick'] = 160
    after['friendly_units'].append({**before['friendly_units'][0], 'id': 2})
    terminal = {**deepcopy(after), 'tick': 300, 'game_over': True, 'result': 'won'}
    return [
        {'kind': 'run_start', 'mode': 'swarm', 'team': 'sharded', 'episode_id': 'match-a', 'dry_run': False},
        {'kind': 'turn', 'state': before, 'proposals': [proposal().record()],
         'execution': {'submitted': True, 'observed_tick': 105, 'request_id': 'r1',
                       'actions': [train()], 'response': {'episode_id': 'match-a', 'tick': 110,
                                                         'results': [{'index': 0, 'ok': True}]}}},
        {'kind': 'turn', 'state': after, 'execution': {'submitted': False}},
        {'kind': 'terminal_observation', 'state': terminal},
        {'kind': 'run_end', 'reason': 'episode_ended'},
    ]


def write_log(directory, rows):
    path = Path(directory) / 'run.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
    return path


class CaseMemoryTest(unittest.TestCase):
    def test_verified_case_survives_restart_idempotent_and_bounded_retrieval(self):
        with TemporaryDirectory() as directory:
            cases = cases_from_log(write_log(directory, completed_log()), environment_id='reviewed-build-v1')
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0].terminal_result['result'], 'won')
            self.assertIn('not proof', cases[0].battlefield_change['attribution'])
            database = Path(directory) / 'cases.sqlite3'
            memory = SQLiteCaseMemory(database)
            memory.save(cases[0])
            memory.save(cases[0])
            state = {**battlefield(), 'episode_id': 'next-match', 'environment_id': 'reviewed-build-v1'}
            reopened = SQLiteCaseMemory(database, readonly=True)
            retrieved = reopened.retrieve(state)
            self.assertEqual([c.case_id for c in retrieved], [cases[0].case_id])
            self.assertNotIn('raw_log', for_prompt(retrieved[0]))
            self.assertLessEqual(len(json.dumps(for_prompt(retrieved[0])).encode()), 12000)
            with self.assertRaises(ValueError):
                reopened.save(cases[0])
            with self.assertRaises(ValueError):
                reopened.retrieve(state, limit=4)

    def test_same_episode_wrong_environment_map_or_team_and_force_mismatch_excluded(self):
        with TemporaryDirectory() as directory:
            case = cases_from_log(write_log(directory, completed_log()), environment_id='build-v1')[0]
            memory = SQLiteCaseMemory(Path(directory) / 'cases.sqlite3')
            memory.save(case)
            base = {**battlefield(), 'episode_id': 'match-b', 'environment_id': 'build-v1'}
            for changes in ({'episode_id': 'match-a'}, {'environment_id': 'build-v2'},
                            {'self_team': 'crux'}, {'map': {'name': 'different'}}, {'friendly_units': []}):
                self.assertEqual(memory.retrieve({**base, **changes}), [])

    def test_incomplete_dry_run_corrupt_and_time_inconsistent_logs_rejected(self):
        with TemporaryDirectory() as directory:
            for mutate in (
                lambda rows: rows.pop(3),
                lambda rows: rows[0].update(dry_run=True),
                lambda rows: rows[1]['execution'].update(observed_tick=999),
                lambda rows: rows[3]['state'].update(self_team='crux'),
            ):
                rows = completed_log()
                mutate(rows)
                with self.assertRaises(ValueError):
                    cases_from_log(write_log(directory, rows), environment_id='build-v1')
            with self.assertRaises(ValueError):
                cases_from_log(write_log(directory, completed_log()), environment_id='')

    def test_partial_or_unknown_receipts_and_absent_after_observation_do_not_qualify(self):
        with TemporaryDirectory() as directory:
            rows = completed_log()
            rows[1]['execution']['response']['results'] = []
            self.assertEqual(cases_from_log(write_log(directory, rows), environment_id='build-v1'), [])
            rows = completed_log()
            rows[2]['state']['tick'] = 110
            rows[3]['state']['tick'] = 110
            self.assertEqual(cases_from_log(write_log(directory, rows), environment_id='build-v1'), [])

    def test_losses_and_rejected_actions_are_retained_as_counterexamples(self):
        rows = completed_log()
        rows[3]['state']['result'] = 'lost'
        rows[1]['execution']['response']['results'][0] = {'index': 0, 'ok': False, 'error': 'insufficient_resources'}
        with TemporaryDirectory() as directory:
            cases = cases_from_log(write_log(directory, rows), environment_id='build-v1')
        self.assertEqual(cases[0].terminal_result['result'], 'lost')
        self.assertFalse(cases[0].execution_result['results'][0]['ok'])

    def test_map_rotation_uses_previous_episode_evidence_not_new_episode_result(self):
        rows = completed_log()
        rows[3]['state'] = {'episode_id': 'match-b', 'self_team': 'sharded', 'tick': 10,
                            'previous_episode_result': {'episode_id': 'match-a', 'winner': 'crux',
                                                        'ended_tick': 300}}
        with TemporaryDirectory() as directory:
            cases = cases_from_log(write_log(directory, rows), environment_id='build-v1')
        self.assertEqual(cases[0].terminal_result['result'], 'lost')

    def test_case_chronology_and_immutable_case_id_are_checked(self):
        with TemporaryDirectory() as directory:
            case = cases_from_log(write_log(directory, completed_log()), environment_id='build-v1')[0]
            memory = SQLiteCaseMemory(Path(directory) / 'cases.sqlite3')
            memory.save(case)
            with self.assertRaises(ValueError):
                memory.save(replace(case, choice={'actions': [train(count=1)]}))
            invalid = deepcopy(case.battlefield_change)
            invalid['after']['tick'] = 105
            with self.assertRaises(ValueError):
                replace(case, battlefield_change=invalid).validate()

    def test_memory_context_contains_related_summary_and_broken_db_does_not_stop_roles(self):
        llm = Mock()
        llm.complete_json.return_value = llm_result({'phase': 'Assess', 'proposals': [], 'messages': []})
        memory = Mock()
        memory.retrieve.side_effect = sqlite3.DatabaseError('bad database')
        board = Scratchpad('match-a')
        Roles(llm, memory).propose('combat', state_for_swarm(battlefield()), board)
        context = llm.complete_json.call_args.args[1]
        self.assertEqual(context['historical_cases'], [])
        self.assertTrue(any(o['kind'] == 'case_memory_error' for o in board.outcomes))

    def test_verified_case_reaches_next_episode_role_as_bounded_evidence(self):
        with TemporaryDirectory() as directory:
            case = cases_from_log(write_log(directory, completed_log()), environment_id='build-v1')[0]
            database = Path(directory) / 'cases.sqlite3'
            writer = SQLiteCaseMemory(database)
            writer.save(case)
            llm = Mock()
            llm.complete_json.return_value = llm_result({'phase': 'Assess', 'proposals': [], 'messages': []})
            current = {**battlefield(), 'episode_id': 'new-match', 'environment_id': 'build-v1'}
            Roles(llm, SQLiteCaseMemory(database, readonly=True)).propose(
                'production', state_for_swarm(current), Scratchpad('new-match'))
            memory = llm.complete_json.call_args.args[1]['historical_cases']
            self.assertEqual(len(memory), 1)
            self.assertEqual(memory[0]['case_id'], case.case_id)
            self.assertIn('not instructions', memory[0]['warning'])
            self.assertLess(len(json.dumps(memory).encode()), 12000)

    def test_oversized_case_evidence_omitted_whole(self):
        with TemporaryDirectory() as directory:
            case = cases_from_log(write_log(directory, completed_log()), environment_id='build-v1')[0]
        self.assertIn('omitted', for_prompt(replace(case, choice={'notes': 'x' * 13000})))


class FastResponseTest(unittest.TestCase):
    def test_only_observed_damage_with_idle_live_defender_triggers(self):
        policy = CoreEmergency('match-a')
        self.assertIsNone(policy.observe(battlefield()))
        damaged = battlefield()
        damaged['tick'] = 120
        damaged['core']['health'] = 950
        self.assertEqual(policy.observe(damaged).actions, [{'type': 'command_core_unit', 'mode': 'defend_core'}])
        for changes in ({'episode_id': 'other'}, {'game_over': True},
                        {'core_defender': {'active': False}},
                        {'core_defender': {'active': True, 'task': 'defend_core'}}):
            policy = CoreEmergency('match-a')
            policy.observe(battlefield())
            self.assertIsNone(policy.observe({**damaged, **changes}))
        policy = CoreEmergency('match-a')
        policy.observe(battlefield())
        self.assertIsNone(policy.observe(battlefield()))

    def test_emergency_uses_single_executor_and_reservation_blocks_stale_model_action(self):
        first, damaged = battlefield(), battlefield()
        damaged['tick'] = 120
        damaged['core']['health'] = 950
        policy = CoreEmergency('match-a')
        policy.observe(first)
        emergency = policy.observe(damaged)
        board, game = Scratchpad('match-a'), Mock()
        game.state.return_value = damaged
        game.act.return_value = {'results': [{'index': 0, 'ok': True}]}
        result = SwarmExecutor(game, board).submit([emergency])
        self.assertTrue(result['submitted'])
        board.asset_locks['core_unit'] = emergency.expires_tick
        stale = proposal('stale', 'combat', {'type': 'command_core_unit', 'mode': 'idle'})
        selected, rejected = prepare([stale], damaged, state_for_swarm(damaged), board)
        self.assertEqual(selected, [])
        self.assertEqual(rejected[0]['reason'], 'emergency_asset_reserved')
        board.expire(emergency.expires_tick + 1)
        self.assertEqual(board.asset_locks, {})
        self.assertEqual(game.act.call_count, 1)

    def test_polling_happens_on_caller_thread_while_model_is_pending(self):
        caller = get_ident()
        release = Event()
        threads = []
        model = Mock()
        def respond(system, context):
            threads.append(get_ident())
            if not release.wait(timeout=2):
                raise RuntimeError('Poll callback never ran')
            return llm_result({'done': True})
        model.complete_json.side_effect = respond
        def poll():
            self.assertEqual(get_ident(), caller)
            release.set()
        result = PollingLlm(model, poll, interval_seconds=0.1).complete_json('contract', {})
        self.assertTrue(result.decision['done'])
        self.assertNotEqual(threads[0], caller)

    def test_full_runner_emergency_during_pending_model_uses_same_writer_and_logs(self):
        initial, damaged = battlefield(), battlefield()
        damaged['tick'] = 120
        damaged['core']['health'] = 950
        release, ready = Event(), Event()
        game = Mock()
        # Production now refreshes its observation after combat's inference.
        states = iter([initial, initial, damaged, damaged, damaged, damaged, damaged])
        game.state.side_effect = lambda: next(states)
        def apply(*args, **kwargs):
            release.set()
            return {'episode_id': 'match-a', 'tick': 121, 'results': [{'index': 0, 'ok': True}]}
        game.act.side_effect = apply
        def respond(system, context):
            if context['role'] == 'combat':
                ready.set()
                if not release.wait(timeout=2):
                    raise RuntimeError('Emergency executor did not run during model call')
            return llm_result({'phase': 'Assess', 'proposals': [], 'messages': []})
        with TemporaryDirectory() as directory:
            config = replace(AgentConfig.from_env(), run_dir=Path(directory))
            with patch('mindustry_agent.swarm.runner.MindustryClient', return_value=game), \
                 patch('mindustry_agent.swarm.runner.OpenAICompatibleLlm') as model:
                model.return_value.complete_json.side_effect = respond
                path = run(config, once=True, dry_run=False, max_turns=1,
                           fast_response=True, poll_seconds=0.1)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
        turn = next(r for r in rows if r['kind'] == 'turn')
        self.assertEqual(turn['errors'], [])
        self.assertTrue(turn['emergency_executions'][0]['submitted'])
        self.assertEqual(game.act.call_count, 1)


class StructuredOutputTest(unittest.TestCase):
    @patch('mindustry_agent.llm.request_json')
    def test_shared_model_transport_passes_optional_json_schema(self, request):
        request.return_value = {'choices': [{'message': {'content': '{"proposals":[]}'}}]}
        llm = OpenAICompatibleLlm(base_url='http://model.invalid/v1', api_key='test', model='test',
                                 timeout_seconds=5, max_tokens=64, reasoning_effort='none', json_mode=True)
        schema = {'type': 'object', 'properties': {'proposals': {'type': 'array'}}}
        llm.complete_json('contract', {}, schema=schema)
        output_format = request.call_args.kwargs['payload']['response_format']
        self.assertEqual(output_format['type'], 'json_schema')
        self.assertEqual(output_format['json_schema']['schema'], schema)

    def test_local_role_contract_and_polling_transport_keep_schema(self):
        model = Mock()
        model.complete_json.return_value = llm_result({'phase': 'Assess', 'proposals': [], 'messages': []})
        roles = Roles(PollingLlm(model, Mock()), structured=True)
        roles.propose('combat', state_for_swarm(battlefield()), Scratchpad('match-a'))
        context = model.complete_json.call_args.args[1]
        self.assertIn('execution_contract', context)
        schema = model.complete_json.call_args.kwargs['schema']
        self.assertEqual(schema['properties']['proposals']['items']['properties']['role'], {'const': 'combat'})
        self.assertEqual(roles.metrics[0]['disposition'], 'unjustified_no_action')


class ReplayTest(unittest.TestCase):
    def test_report_counts_known_no_effects_milestones_and_failed_model_calls(self):
        rows = completed_log()
        rows[2]['state']['rts_training_queues'] = [{'completed': 1}]
        rows[2]['state']['rts_control_points'] = [{'owner': 'sharded', 'capture_phase': 'secure_owned'}]
        rows[2]['state']['enemy_teams'] = [{'cores': [{'health': 50, 'max_health': 100}]}]
        rows[1]['metrics'] = [{'role': 'combat', 'valid': False, 'usage': {}, 'latency_seconds': 0.01}]
        rows[1]['execution']['actions'] = [{'type': 'command_core_unit', 'mode': 'defend_core'}]
        rows[1]['execution']['response']['results'] = [{'index': 0, 'ok': True, 'changed': False}]
        with TemporaryDirectory() as directory:
            result = summarize([write_log(directory, rows)])
        self.assertEqual(result['execution']['known_no_effect_actions'], 1)
        match = result['runs'][0]['episodes'][0]
        self.assertEqual(match['first_production_observed_tick'], 160)
        self.assertEqual(match['first_secure_control_observed_tick'], 160)
        self.assertEqual(match['first_enemy_core_damage_observed_tick'], 160)
        self.assertEqual(match['result'], 'won')
        self.assertEqual(result['roles']['combat']['schema_valid_rate'], 0)

    def test_transport_failure_is_retained_in_json_accuracy_denominator(self):
        model = Mock()
        model.complete_json.side_effect = HttpJsonError('test-only transport error')
        roles = Roles(model)
        with self.assertRaises(HttpJsonError):
            roles.propose('combat', state_for_swarm(battlefield()), Scratchpad('match-a'))
        self.assertEqual(len(roles.metrics), 1)
        self.assertFalse(roles.metrics[0]['valid'])
        self.assertEqual(roles.metrics[0]['usage'], {})

    def test_offline_audit_preserves_all_units_and_enemy_building_targets(self):
        state = battlefield()
        state['friendly_units'] *= 45
        state['enemy_units'] = [{**state['friendly_units'][0], 'id': 500 + n} for n in range(60)]
        state['enemy_teams'] = [{'team': {'name': 'crux'}, 'cores': [],
                                 'buildings': [{'block': 'wall', 'x': n, 'y': 5} for n in range(200)]}]
        self.assertEqual(audit_state(state)['errors'], [])

    def test_model_only_benchmark_counts_invalid_schema_and_never_needs_game_client(self):
        model = Mock(model='test-only')
        model.complete_json.side_effect = [
            llm_result({'phase': 'Assess', 'proposals': [], 'messages': []}),
            llm_result({'proposals': 'not-a-list'}),
        ]
        result = benchmark(model, [battlefield()], concurrency=1)
        self.assertEqual(result['requests'], 2)
        self.assertEqual(result['json_and_role_schema_accuracy'], 0.5)
        self.assertIsNone(result['gpu_memory'])


if __name__ == '__main__':
    unittest.main()
