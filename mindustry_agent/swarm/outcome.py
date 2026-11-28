"""Report generation, selection and latest-state executability independently."""
from __future__ import annotations


def execution_summary(proposals, selected, arbitration_rejected, execution, errors=()) -> dict:
    generated = {p.proposal_id for p in proposals}
    chosen = {p.proposal_id for p in selected}
    rejected = {r['proposal_id'] for r in arbitration_rejected + execution.get('rejected', [])
                if 'proposal_id' in r}
    executable = set(execution.get('owners', []))
    successful = generated & chosen & executable - rejected
    return {'generated_proposals': len(proposals), 'selected_proposals': len(selected),
            'executable_actions': len(execution.get('actions', [])), 'rejected_proposals': len(rejected),
            'executable_proposal_ids': sorted(successful),
            'dry_run_success': bool(successful and execution.get('actions') and not errors
                and execution.get('dry_run') is True and execution.get('submitted') is False
                and execution.get('latest_state_preflight_passed') is True)}
