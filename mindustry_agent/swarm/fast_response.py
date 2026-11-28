"""Optional narrow emergency policy and cooperative model-wait polling."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from copy import deepcopy
from uuid import uuid4

from .proposals import Proposal


class CoreEmergency:
    """Observed primary-core damage -> defend_core, once per short reservation.

    No speculative threat radius, army composition, production or tactical movement.
    A first observation, map rotation, same tick or inactive defender never triggers.
    """
    def __init__(self, episode: str, *, hold_ticks: float = 180):
        if hold_ticks <= 0:
            raise ValueError('hold_ticks must be positive')
        self.episode = episode
        self.hold_ticks = hold_ticks
        self.previous = None

    def observe(self, raw: dict) -> Proposal | None:
        previous, self.previous = self.previous, raw
        if (previous is None or str(raw.get('episode_id')) != self.episode
                or str(previous.get('episode_id')) != self.episode
                or not raw.get('playing') or raw.get('game_over')):
            return None
        tick = raw['tick']
        before, core = previous.get('core') or {}, raw.get('core') or {}
        defender = raw.get('core_defender') or {}
        if (tick <= previous.get('tick', tick) or (core.get('x'), core.get('y')) != (before.get('x'), before.get('y'))
                or not all(isinstance(c.get('health'), (int, float)) for c in (before, core))
                or not 0 < core['health'] < before['health'] or not defender.get('active')
                or defender.get('task') in {'defend_core', 'intercept'} or 'task' not in defender):
            return None
        return Proposal.parse({
            'role': 'combat', 'proposal_id': f'emergency:{tick}:{uuid4().hex}',
            'observed_tick': tick, 'expires_tick': tick + self.hold_ticks,
            'goal': 'Protect the core while strategic inference is pending',
            'evidence': [f'Core health decreased {before["health"]} -> {core["health"]} across current observations'],
            'required_resources': {}, 'required_unit_ids': [],
            'actions': [{'type': 'command_core_unit', 'mode': 'defend_core'}],
            'preconditions': [
                {'path': ['core', 'health'], 'op': 'lte', 'value': core['health']},
                {'path': ['core_defender', 'active'], 'op': 'eq', 'value': True},
                {'path': ['core_defender', 'id'], 'op': 'eq', 'value': defender.get('id')},
                {'path': ['core_defender', 'task'], 'op': 'eq', 'value': defender['task']},
            ],
            'depends_on': [], 'exclusive_keys': ['core_unit'],
        }, 'combat', tick)


class PollingLlm:
    """Only transport runs in the worker; all board mutation/execution stays on caller.

    No concurrent model calls. Poll callback must serialize through SwarmExecutor.
    Shutdown waits for the configured HTTP timeout rather than abandoning a request.
    """
    def __init__(self, llm, poll, *, interval_seconds: float = 1):
        if interval_seconds < 0.1:
            raise ValueError('Polling interval must be at least 0.1 seconds')
        self.llm, self.poll, self.interval = llm, poll, interval_seconds

    def complete_json(self, system: str, context: dict, **kwargs):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='swarm-model') as pool:
            future = pool.submit(self.llm.complete_json, system, deepcopy(context), **kwargs)
            while True:
                try:
                    return future.result(timeout=self.interval)
                except TimeoutError:
                    if future.done():
                        return future.result()  # underlying transport raised TimeoutError
                    self.poll()
