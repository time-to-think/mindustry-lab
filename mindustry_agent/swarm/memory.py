from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .proposals import Proposal, number, text
from .limits import MAX_TECHNICAL_TTL_TICKS


@dataclass
class Scratchpad:
    """Episode-local working state. Execution receipts are not strategic learning."""
    episode_id: str
    proposals: dict[str, dict] = field(default_factory=dict)
    messages: dict[str, dict] = field(default_factory=dict)
    outcomes: list[dict] = field(default_factory=list)
    directive: str = ''
    phases: dict[str, str] = field(default_factory=dict)
    submitted_ids: set[str] = field(default_factory=set)
    successful_ids: set[str] = field(default_factory=set)
    arbitrated_replies: set[str] = field(default_factory=set)
    asset_locks: dict[str, float] = field(default_factory=dict)
    active_plans: dict[str, dict] = field(default_factory=dict)

    def expire(self, tick: float) -> None:
        self.proposals = {k: v for k, v in self.proposals.items()
                          if v['expires_tick'] >= tick and k not in self.submitted_ids}
        self.messages = {k: v for k, v in self.messages.items() if v['expires_tick'] >= tick}
        self.asset_locks = {k: until for k, until in self.asset_locks.items() if until >= tick}
        self.active_plans = {k: p for k, p in self.active_plans.items()
                             if p.get('episode_id') == self.episode_id and p.get('expires_tick', -1) >= tick}

    def add(self, proposals: list[Proposal]) -> None:
        for proposal in proposals:
            if proposal.proposal_id in self.proposals or proposal.proposal_id in self.submitted_ids:
                raise ValueError(f'Duplicate proposal ID: {proposal.proposal_id}')
        if len({p.proposal_id for p in proposals}) != len(proposals):
            raise ValueError('Duplicate proposal IDs in response')
        if len(self.proposals) + len(proposals) > 48:
            raise ValueError('Proposal board full; wait for expiry')
        self.proposals.update({p.proposal_id: p.record() for p in proposals})

    def add_messages(self, messages: list[dict], role: str, tick: float) -> None:
        if not isinstance(messages, list) or len(messages) > 12:
            raise ValueError('At most 12 messages per role')
        parsed = {}
        for raw in messages:
            if not isinstance(raw, dict) or raw.get('kind') not in {'request', 'reply'}:
                raise ValueError('Message must be request or reply')
            if (raw['kind'] == 'request' and role != 'combat'
                    or raw['kind'] == 'reply' and role != 'production'):
                raise ValueError('Troop request direction is combat -> production; only production replies')
            identifier = text(raw['message_id'])
            if identifier in self.messages or identifier in parsed:
                raise ValueError('Duplicate message ID')
            target = raw['to_role']
            if target not in {'production', 'combat'} or target == role:
                raise ValueError('Invalid recipient')
            expires = number(raw['expires_tick'])
            if not tick <= expires <= tick + MAX_TECHNICAL_TTL_TICKS:
                raise ValueError('Invalid message expiry')
            message = {
                'message_id': identifier, 'from_role': role, 'to_role': target,
                'kind': raw['kind'], 'observed_tick': tick, 'expires_tick': expires,
                'goal': text(raw['goal']), 'evidence': text(raw['evidence']),
            }
            if raw['kind'] == 'request':
                count = raw['count']
                if type(count) is not int or count < 1:
                    raise ValueError('Request count must be a positive integer')
                message.update(unit=text(raw['unit']), count=count,
                               needed_by_tick=number(raw['needed_by_tick']))
            else:
                request = self.messages.get(raw['reply_to'])
                if (not request or request['kind'] != 'request' or request['to_role'] != role
                        or request['from_role'] != target or request['expires_tick'] < tick):
                    raise ValueError('Reply must reference a live addressed request')
                count = raw['feasible_count']
                if type(count) is not int or count < 0:
                    raise ValueError('feasible_count must be a nonnegative integer')
                eta = raw['estimated_ready_tick']
                if eta is not None and number(eta) < tick:
                    raise ValueError('Reply ETA precedes observation')
                message.update(reply_to=request['message_id'], feasible_count=count,
                               estimated_ready_tick=eta)
            parsed[identifier] = message
        if len(self.messages) + len(parsed) > 100:
            raise ValueError('Working message board full; wait for expiry')
        self.messages.update(parsed)

    def record(self, record: dict) -> None:
        self.outcomes.append(record)
        self.outcomes = self.outcomes[-32:]

    def snapshot(self) -> dict:
        return {
            'episode_id': self.episode_id, 'directive': self.directive,
            'proposals': list(self.proposals.values()), 'messages': list(self.messages.values()),
            'recent_outcomes': self.outcomes[-12:],
            'asset_locks': self.asset_locks,
            'active_plans': list(self.active_plans.values())[-12:],
            'meaning': 'Working hypotheses, reservations and receipts; current server facts override these.',
        }


@dataclass(frozen=True)
class VerifiedCase:
    case_id: str
    episode_id: str
    situation: dict
    choice: dict
    execution_result: dict
    battlefield_change: dict
    applicability: dict
    terminal_result: dict
    evidence_refs: tuple[str, ...]

    def validate(self) -> None:
        if not all((self.case_id, self.episode_id, self.situation, self.choice,
                    self.execution_result, self.battlefield_change, self.applicability,
                    self.terminal_result, self.evidence_refs)):
            raise ValueError('A case requires situation, choice, outcome, change, conditions and terminal evidence')
        if (self.terminal_result.get('episode_id') != self.episode_id
                or self.terminal_result.get('result') not in {'won', 'lost', 'draw'}):
            raise ValueError('A verified terminal result from this episode is required')
        if not self.battlefield_change.get('before') or not self.battlefield_change.get('after'):
            raise ValueError('Time-separated before/after battlefield evidence is required')
        before, after = self.battlefield_change['before'], self.battlefield_change['after']
        applied = number(self.execution_result['applied_tick'])
        if not number(before['tick']) <= applied < number(after['tick']) <= number(self.terminal_result['ended_tick']):
            raise ValueError('Case requires before <= execution < after <= terminal ticks')
        if any(s.get('episode_id') != self.episode_id for s in (self.situation, before, after)):
            raise ValueError('Cross-episode observation in case')
        compatible = self.applicability['compatibility']
        if any(s.get('compatibility') != compatible for s in (self.situation, before, after)):
            raise ValueError('Case environment mismatch')
        if not self.battlefield_change.get('attribution'):
            raise ValueError('Case must state attribution limitations')
        results = self.execution_result.get('results', [])
        if not results or any(type(r.get('ok')) is not bool for r in results):
            raise ValueError('Known positive or negative execution receipts required')


class CaseMemory(Protocol):
    """Future backend: validate terminal provenance and causal attribution before save.

    Store wins, losses and counterexamples. Server acceptance alone never qualifies.
    Retrieval must respect map/mode/version, force/economy, applicability and uncertainty.
    Runtime retrieval is opt-in; offline ingestion requires completed run evidence.
    """
    def save(self, case: VerifiedCase) -> None: ...
    def retrieve(self, situation: dict, *, limit: int = 3) -> list[VerifiedCase]: ...
