"""Conservative, observable semantic warnings; never a strategy/action rewriter."""
from __future__ import annotations

import re
from .contracts import rows


def alignment_warnings(proposals, state: dict) -> list[dict]:
    production = state.get('offensive_production') or {}
    productive = {e['factory'] for e in production.get('factories', []) if e.get('plans')}
    productive |= {e['reconstructor'] for e in production.get('reconstructors', []) if e.get('upgrades')}
    defensive = {e['name'] for e in rows((state.get('rts_defense') or {}).get('structure_catalog') or {},
                                       'structure_columns')}
    warnings = []
    for p in proposals:
        placed = {a.get('block') for a in p.actions if a['type'] == 'place'}
        unit_goal = re.search(r'\b(?:train(?:ing)?|produc(?:e|ing|tion))\b.*\bunits?\b|'
                              r'\bunits?\b.*\b(?:train(?:ing)?|production)\b|\bcombat\b.*\bproduction\b|'
                              r'\bproduction\b.*\binfrastructure\b|유닛.{0,20}생산|병력.{0,20}생산',
                              p.goal, re.I)
        if (unit_goal and placed and placed <= defensive and not placed & productive
                and not any(a['type'] in {'train_units', 'upgrade_units'} for a in p.actions)):
            warnings.append({'proposal_id': p.proposal_id, 'reason': 'possible_goal_action_mismatch',
                'goal': p.goal, 'placed_blocks': sorted(placed),
                'observed_capability': 'defense structures without observed unit production capability',
                'severity': 'warning', 'assessment': 'heuristic suspicion, not a strategy verdict; no action changed'})
    return warnings
