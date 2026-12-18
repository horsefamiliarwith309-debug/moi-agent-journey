"""Advance frozen, already-published J2 Workflows; never migrate or recreate them.

A step either submits one untouched case (explicit opt-in) or reconciles the
exact recorded execution. No subprocess or connection timeout authorizes retry.
The local journal is crash-recoverable on the same filesystem, not a Catalog ledger.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
import re
from pathlib import Path
import subprocess

try:
    from . import j2_fixed_workflow_preflight as preflight, j2_journal as storage
except ImportError:
    import j2_fixed_workflow_preflight as preflight
    import j2_journal as storage

FINAL = {'completed', 'failed', 'canceled', 'cancelled'}
RUNNING = {'ready', 'pending', 'queued', 'running', 'submitted'}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def load(path):
    return json.loads(path.read_bytes())


def scope_fingerprint(state):
    return storage.json_digest({
        'workspace_id': state['workspace_id'], 'version': state['version'],
        'audit_sha256': state['audit_sha256'], 'runner_commit': state['runner_commit'],
        'baseline_id': state.get('baseline_id', preflight.BASELINE_ID),
        'model': state.get('model'), 'contract_sha256': state.get('contract_sha256'),
        'full_scope': state['full_scope'],
        'cases': [{k: row[k] for k in ('case_id', 'workflow_id', 'automation_id',
                  'historical_workflow_version_id', 'case_sha256', 'scoring_policy',
                  'checkpoint_registry_sha256', 'domain', 'exclusive') if k in row or k not in {'domain', 'exclusive'}}
                  for row in state['cases']],
    })


@contextmanager
def lock(path):
    descriptor = os.open(path.with_suffix('.flock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('another_driver_is_active') from None
        yield
    finally:
        os.close(descriptor)


def freeze(audit_path, state_path, selected=None):
    raw = audit_path.read_bytes()
    audit = json.loads(raw)
    live = audit.get('live') or {}
    baseline_id = audit.get('baseline_id')
    runner_commit = audit.get('runner_commit_checked_for_case_files')
    model, contract = audit.get('model'), audit.get('contract_sha256')
    if (audit.get('endpoint') != preflight.ENDPOINT or not preflight.is_uuid(audit.get('workspace_id'))
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{2,127}', baseline_id or '')
            or audit.get('case_count') != preflight.CASE_COUNT
            or not re.fullmatch(r'[a-f0-9]{40}', runner_commit or '')
            or (model is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', model))
            or (contract is not None and not re.fullmatch(r'[a-f0-9]{64}', contract))
            or live.get('status') != 'ready_for_small_batch' or live.get('ready') != preflight.CASE_COUNT
            or not live.get('version_before') or live.get('version_before') != live.get('version_after')):
        raise ValueError('approved_live_inventory_missing')
    inventory = preflight.by_case(audit['cases'])
    observations = preflight.by_case(live['rows'])
    if len(inventory) != preflight.CASE_COUNT or set(inventory) != set(observations):
        raise ValueError('published_inventory_scope_mismatch')
    order = list(inventory) if selected is None else selected
    if not order or len(set(order)) != len(order) or not set(order) <= set(inventory):
        raise ValueError('selected_scope_outside_frozen_inventory')
    cases = []
    for cid in order:
        approved, observed = inventory[cid], observations[cid]
        version = approved['historical_workflow_version_id']
        if (observed.get('state') != 'ready' or observed.get('published_version_id') != version
                or not preflight.is_uuid(version) or not preflight.is_uuid(approved.get('workflow_id'))):
            raise ValueError('published_identity_missing:' + cid)
        cases.append({**approved, 'state': 'not_run', 'attempts': 0})
    state = {'schema_version': 1, 'created_at': utc_now(), 'audit_sha256': preflight.sha(raw),
             'workspace_id': audit['workspace_id'], 'version': live['version_after'],
             'baseline_id': baseline_id, 'model': model, 'contract_sha256': contract,
             'runner_commit': runner_commit, 'full_scope': len(order) == preflight.CASE_COUNT, 'cases': cases}
    state['ordered_scope_sha256'] = scope_fingerprint(state)
    storage.write_json(state_path, state, exclusive=True)
    return state


def validate_scope(state):
    rows = preflight.by_case(state['cases'])
    if (state.get('schema_version') != 1
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{2,127}', state.get('baseline_id', preflight.BASELINE_ID))
            or not re.fullmatch(r'[a-f0-9]{40}', state.get('runner_commit') or '')
            or (state.get('model') is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', state['model']))
            or (state.get('contract_sha256') is not None and not re.fullmatch(r'[a-f0-9]{64}', state['contract_sha256']))
            or len(rows) != len(state['cases']) or not rows
            or (state.get('full_scope') and len(rows) != preflight.CASE_COUNT)
            or not preflight.is_uuid(state.get('workspace_id'))):
        raise ValueError('driver_state_invalid')
    if scope_fingerprint(state) != state['ordered_scope_sha256']:
        raise ValueError('frozen_scope_modified')


def summary(state):
    counts = {}
    for row in state['cases']:
        counts[row['state']] = counts.get(row['state'], 0) + 1
    return {'version': state['version'], 'case_count': len(state['cases']), 'counts': counts,
            'baseline_id': state.get('baseline_id', preflight.BASELINE_ID), 'model': state.get('model'),
            'contract_sha256': state.get('contract_sha256'),
            'execution_complete': counts.get('result_read_back') == len(state['cases']),
            'quality_complete': False, 'scope_sha256': state['ordered_scope_sha256']}


def command(workspace, *args):
    try:
        return subprocess.run(['moi-cli', '-auth', 'moi', '-endpoint', preflight.ENDPOINT, '-o',
                               '-no-interactive', '-request-timeout', '20s', '-workspace-id', workspace, *args],
                              env=preflight.production_cli_environment(), text=True, capture_output=True, timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        return None


def dispatch(workspace, workflow):
    run = command(workspace, 'workflow', 'run', '--workflow-id', workflow)
    if run is None or run.returncode:
        return None
    try:
        return json.loads(run.stdout)
    except ValueError:
        return None


def exact_execution(data, row):
    return isinstance(data, dict) and data.get('execution_id') == row.get('execution_id') \
        and data.get('workflow_id') == row['workflow_id']


def accepted_receipt(payload, workflow):
    item = payload.get('workflow_run') if isinstance(payload, dict) else None
    if isinstance(item, dict) and item.get('workflow_id') == workflow \
            and preflight.is_uuid(item.get('execution_id')):
        return item['execution_id']
    return None


def step(state_path, *, case_id=None, allow_dispatch=False, get_version=preflight.version,
         read=preflight.read_cli, submit=dispatch):
    with lock(state_path):
        state = load(state_path)
        validate_scope(state)
        if case_id is None:
            case = next((row for row in state['cases'] if row['state'] != 'result_read_back'), None)
        else:
            case = next((row for row in state['cases'] if row['case_id'] == case_id), None)
            if case is None or case['state'] == 'result_read_back':
                raise ValueError('selected_case_not_actionable')
        if case is None:
            return {'event': 'no_remaining_execution', **summary(state)}
        cid, workspace, wid = case['case_id'], state['workspace_id'], case['workflow_id']
        case_dir = state_path.with_suffix('.evidence') / cid
        receipt_path = case_dir / 'submission-receipt.json'
        expected_version = case['historical_workflow_version_id']
        if case['state'] in {'submitting', 'submission_unknown'}:
            if not receipt_path.is_file():
                if case['state'] != 'submission_unknown':
                    case['state'] = 'submission_unknown'
                    storage.write_json(state_path, state)
                return {'event': 'submission_unknown_no_retry', 'case_id': cid}
            execution_id = accepted_receipt(load(receipt_path), wid)
            if execution_id is None:
                return {'event': 'submission_unknown_no_retry', 'case_id': cid}
            case.update(state='in_progress', execution_id=execution_id)
            storage.write_json(state_path, state)
        if case['state'] == 'not_run':
            if not allow_dispatch:
                return {'event': 'dispatch_not_requested', 'case_id': cid}
            if get_version() != state['version']:
                return {'event': 'service_version_drift', 'case_id': cid}
            published = preflight.inspect(workspace, case, read, expected_model=state.get('model'))
            if published.get('state') != 'ready' or published.get('published_version_id') != expected_version:
                return {'event': 'pre_dispatch_resource_not_ready', 'case_id': cid, 'reason': published['state']}
            case.update(state='submitting', attempts=1, submitted_intent_at=utc_now())
            storage.write_json(state_path, state)
            response = submit(workspace, wid)
            execution_id = accepted_receipt(response, wid)
            if execution_id is None:
                case['state'] = 'submission_unknown'
                storage.write_json(state_path, state)
                return {'event': 'submission_unknown_no_retry', 'case_id': cid}
            storage.write_json(receipt_path, response, exclusive=True)
            case.update(state='in_progress', execution_id=execution_id)
            storage.write_json(state_path, state)
            return {'event': 'one_execution_admitted', 'case_id': cid, 'execution_id': case['execution_id']}
        if case['state'] == 'result_unverified':
            return {'event': 'recorded_result_requires_manual_review', 'case_id': cid,
                    'execution_id': case['execution_id'], 'reason': case['reason']}
        if case['state'] != 'in_progress' or not preflight.is_uuid(case.get('execution_id')):
            raise ValueError('invalid_reconciliation_state:' + cid)
        execution = case['execution_id']
        args = ('--workflow-id', wid, '--execution-id', execution)
        status, observed = read(workspace, 'workflow', 'get-run', *args)
        if status != 'read_ok':
            return {'event': 'execution_read_unavailable', 'case_id': cid, 'execution_id': execution, 'reason': status}
        row = observed.get('execution') or {}
        observed_status = row.get('status')
        if not exact_execution(row, case) or row.get('moi_workflow_version_id') != expected_version:
            return {'event': 'execution_identity_unverified', 'case_id': cid, 'execution_id': execution}
        if observed_status not in FINAL:
            return {'event': 'execution_in_progress' if observed_status in RUNNING else 'execution_state_unverified',
                    'case_id': cid, 'execution_id': execution, 'remote_status': observed_status}
        status, payload = read(workspace, 'workflow', 'get-run-result', *args)
        result = (payload or {}).get('result') or {}
        if status != 'read_ok' or not exact_execution(result, case) or result.get('status') != observed_status:
            return {'event': 'result_read_unavailable', 'case_id': cid, 'execution_id': execution, 'reason': status if status != 'read_ok' else 'result_identity_or_status_not_verified'}
        filename = case_dir / 'terminal-result.json'
        if not filename.exists():
            storage.write_json(filename, {'execution': observed, 'workflow_result': payload}, exclusive=True)
        evidence = load(filename)
        if not exact_execution(evidence['execution'].get('execution'), case) \
                or not exact_execution(evidence['workflow_result'].get('result'), case):
            return {'event': 'result_evidence_identity_unverified', 'case_id': cid, 'execution_id': execution}
        if get_version() != state['version']:
            case.update(state='result_unverified', reason='service_version_drift')
            storage.write_json(state_path, state)
            return {'event': 'service_version_drift', 'case_id': cid, 'execution_id': execution}
        case.update(state='result_read_back', remote_status=observed_status, result_sha256=preflight.sha(filename.read_bytes()),
                    result_observed_at=utc_now())
        storage.write_json(state_path, state)
        return {'event': 'terminal_execution_read_back', 'case_id': cid, 'execution_id': execution,
                'remote_status': observed_status, 'quality_verdict': 'not_computed'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    sub = parser.add_subparsers(dest='action', required=True)
    start = sub.add_parser('freeze')
    start.add_argument('--audit', type=Path, required=True)
    scope = start.add_mutually_exclusive_group(required=True)
    scope.add_argument('--case', action='append')
    scope.add_argument('--full-111', action='store_true')
    sub.add_parser('status')
    advance = sub.add_parser('step')
    advance.add_argument('--dispatch', action='store_true', help='explicitly allow submitting one untouched case')
    args = parser.parse_args()
    if args.action == 'freeze':
        value = summary(freeze(args.audit, args.state, args.case))
    elif args.action == 'status':
        state = load(args.state)
        validate_scope(state)
        value = summary(state)
    else:
        value = step(args.state, allow_dispatch=args.dispatch)
    print(json.dumps(value, ensure_ascii=False, indent=2))
    event = value.get('event')
    return 2 if event and event not in {'no_remaining_execution', 'dispatch_not_requested', 'one_execution_admitted',
                                        'execution_in_progress', 'terminal_execution_read_back'} else 0


if __name__ == '__main__':
    raise SystemExit(main())
