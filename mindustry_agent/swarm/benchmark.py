"""Explicit model-only benchmark on replay states. Never submits game actions.

Invoking this command sends inference requests to the configured endpoint. Obtain
shared-resource permission first; it does not start a server or download weights.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from statistics import mean
import time

from ..config import AgentConfig
from ..http_client import HttpJsonError
from ..llm import OpenAICompatibleLlm
from .audit import states_from_logs
from .coordinator import prepare
from .memory import Scratchpad
from .roles import Roles
from .schema import CONTRACT_VERSION, role_schema
from .views import state_for_swarm


def benchmark(llm, states: list[dict], *, concurrency: int = 1, structured: bool = False,
              verify_schema: bool = False) -> dict:
    if type(concurrency) is not int or not 1 <= concurrency <= 4 or not states:
        raise ValueError('Need replay states and concurrency in 1..4')
    schema_validator = None
    if verify_schema:
        from jsonschema import Draft202012Validator
        schema_validator = Draft202012Validator

    def sample(job):
        role, raw = job
        roles = Roles(llm, structured=structured)
        started = time.perf_counter()
        error = None
        valid = False
        proposals = []
        ready, rejected = [], []
        board = Scratchpad(str(raw['episode_id']))
        schema_checks = []
        try:
            state = state_for_swarm(raw)
            proposals, _ = roles.propose(role, state, board)
            valid = True
            ready, rejected = prepare(proposals, raw, state, board)
            if schema_validator is not None:
                schema, _ = role_schema(role, state, Scratchpad(str(raw['episode_id'])))
                checker = schema_validator(schema)
                for response in roles.responses:
                    errors = list(checker.iter_errors(response['response']))
                    schema_checks.append({'attempt': response['attempt'], 'valid': not errors,
                                          'errors': [e.message[:600] for e in errors[:3]]})
                if schema_checks and not schema_checks[-1]['valid']:
                    valid, error = False, 'Final response failed independent JSON Schema validation'
        except (ValueError, KeyError, TypeError, HttpJsonError) as failure:
            error = f'{type(failure).__name__}: {failure}'
        return {'role': role, 'valid': valid, 'error': error,
                'elapsed_seconds': time.perf_counter() - started,
                'proposal_count': len(proposals),
                'actions_after_observed_preflight': sum(len(p.actions) for p in proposals),
                'ready_proposal_count': len(ready), 'readiness_rejections': rejected,
                'disposition': roles.metrics[-1].get('disposition') if roles.metrics else 'transport_or_context_error',
                'no_action_reason': roles.metrics[-1].get('no_action_reason') if roles.metrics else None,
                'model_attempts': len(roles.metrics),
                'json_schema_checks': schema_checks,
                'compiled_reservations': [p.required_resources for p in proposals],
                'preflight_skips': [outcome for outcome in board.outcomes
                                    if outcome.get('kind') == 'observed_preflight'],
                'model_responses': roles.responses,
                'metrics': roles.metrics}

    jobs = [(role, state) for state in states for role in ('combat', 'production')]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(sample, jobs))
    elapsed = time.perf_counter() - started
    latencies = sorted(r['elapsed_seconds'] for r in results)
    calls = sum(len(result['metrics']) for result in results)
    return {'model': llm.model, 'concurrency': concurrency, 'requests': len(jobs), 'model_requests': calls,
            'structured_output': structured, 'action_contract_version': CONTRACT_VERSION,
            'independent_schema_validation': verify_schema,
            'wall_seconds': elapsed, 'requests_per_second': calls / max(elapsed, 1e-9),
            'json_and_role_schema_accuracy': sum(r['valid'] for r in results) / len(results),
            'mean_latency_seconds': mean(latencies),
            'p95_latency_seconds': latencies[max(0, (95 * len(latencies) + 99) // 100 - 1)],
            'samples': results,
            'gpu_memory': None, 'note': 'No GPU allocation is inferred. Poll NVML/nvidia-smi separately with permission. '
                                       'Roles are independent replay samples, not cooperative match win-rate measurements.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', nargs='+', type=Path)
    parser.add_argument('--concurrency', type=int, choices=range(1, 5), default=1)
    parser.add_argument('--max-snapshots', type=int, default=3)
    parser.add_argument('--base-url', help='Override configured model API base URL')
    parser.add_argument('--model', help='Override configured model name')
    parser.add_argument('--max-tokens', type=int, help='Override output token limit')
    parser.add_argument('--structured-output', action='store_true')
    parser.add_argument('--verify-json-schema', action='store_true', help='Independently check responses; requires test extra')
    parser.add_argument('--output', type=Path, help='Write a new UTF-8 report file (does not overwrite)')
    args = parser.parse_args()
    if not 1 <= args.max_snapshots <= 100:
        parser.error('--max-snapshots must be in 1..100')
    states = []
    for _, _, state in states_from_logs(args.logs):
        states.append(state)
        if len(states) >= args.max_snapshots:
            break
    config = AgentConfig.from_env()
    llm = OpenAICompatibleLlm(base_url=args.base_url or config.llm_base_url, api_key=config.llm_api_key,
                             model=args.model or config.llm_model, timeout_seconds=config.llm_timeout_seconds,
                             max_tokens=args.max_tokens or config.llm_max_tokens, reasoning_effort=config.llm_reasoning_effort,
                             json_mode=config.json_mode)
    report = benchmark(llm, states, concurrency=args.concurrency, structured=args.structured_output,
                       verify_schema=args.verify_json_schema)
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(encoded + '\n')
        print(json.dumps({'saved': str(args.output), 'requests': report['requests'],
                          'schema_accuracy': report['json_and_role_schema_accuracy']}))
    else:
        print(encoded)


if __name__ == '__main__':
    main()
