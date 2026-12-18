"""Build and provision a new 111-case Kimi J2 baseline without implicit retries.

The provisioner creates disabled Agent automations, explicitly enables them, and
accepts only exact receipts. Enabling an automation is the production operation
that configures its fixed Workflow. No business execution is dispatched here.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

try:
    from . import j2_fixed_workflow_driver as driver
    from . import j2_fixed_workflow_preflight as preflight
    from . import j2_journal as storage
except ImportError:
    import j2_fixed_workflow_driver as driver
    import j2_fixed_workflow_preflight as preflight
    import j2_journal as storage

MODEL = 'kimi-k3.1-pro'
CASE_IDS = tuple(f'J2-{number:02d}' for number in range(1, 112))
DEFAULT_INSTRUCTION = '''执行固定的 MOI Journey-2 Case，不得改成其他题目或模型。
仓库提交：{repo_commit}
Case：{case_id}
Case SHA-256：{case_sha256}
被测模型：{model}
在仓库根目录执行：python3 tools/j2_case_worker.py --case {case_id} --expected-case-sha256 {case_sha256} --expected-commit {repo_commit} --model {model} --work work-{case_id} --out published-{case_id} --receipt worker-{case_id}.json
保留该 Case 的完整结果、事件和验收证据。提交回执或执行结果不明时不得重新提交，不得用另一次运行覆盖原结果。
'''


def load(path):
    return json.loads(Path(path).read_bytes())


def value(payload):
    item = payload.get('Value', payload) if isinstance(payload, dict) else None
    if not isinstance(item, dict):
        raise ValueError('invalid_resource_response')
    return item


def valid_baseline_id(text):
    return isinstance(text, str) and re.fullmatch(r'j2-kimi111-[a-z0-9][a-z0-9-]{1,119}', text) is not None


def build_plan(repo, workspace_id, agent_id, agent_workspace_id, *, baseline_id=None,
               instruction_template=DEFAULT_INSTRUCTION):
    repo = Path(repo).resolve()
    if not preflight.is_uuid(workspace_id) or not preflight.is_uuid(agent_workspace_id):
        raise ValueError('invalid_workspace_identity')
    if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', agent_id):
        raise ValueError('invalid_runner_agent')
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    if not re.fullmatch(r'[a-f0-9]{40}', commit):
        raise ValueError('invalid_runner_commit')
    try:
        instruction_template.format(repo_commit=commit, case_id='J2-01', case_sha256='a' * 64, model=MODEL)
    except (KeyError, ValueError) as error:
        raise ValueError('invalid_instruction_template') from error
    rows = []
    for cid in CASE_IDS:
        path = repo / 'cases' / 'journey-2' / cid / 'case.json'
        raw = path.read_bytes()
        case = json.loads(raw)
        if case.get('id') != cid or case.get('workspace') != 'journey-2':
            raise ValueError('case_identity_mismatch:' + cid)
        case_sha = preflight.sha(raw)
        instruction = instruction_template.format(repo_commit=commit, case_id=cid, case_sha256=case_sha, model=MODEL)
        rows.append({'case_id': cid, 'case_sha256': case_sha, 'instruction_text': instruction,
                     'domain': 'knowledge' if case.get('domain') == 'knowledge' else 'functional',
                     'exclusive': case.get('domain') == 'knowledge' or case.get('persistent_conversation') is not None
                                  or case.get('executor') == 'persistent'})
    contract = {'schema_version': 1, 'workspace_id': workspace_id, 'agent_id': agent_id,
                'agent_workspace_id': agent_workspace_id, 'model': MODEL, 'runner_commit': commit,
                'instruction_template': instruction_template,
                'cases': [{key: row[key] for key in ('case_id', 'case_sha256', 'domain', 'exclusive')} for row in rows]}
    contract_sha = storage.json_digest(contract)
    baseline_id = baseline_id or 'j2-kimi111-' + contract_sha[:16]
    if not valid_baseline_id(baseline_id):
        raise ValueError('invalid_new_baseline_id')
    cases = []
    for row in rows:
        cid = row['case_id']
        automation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, contract_sha + ':' + baseline_id + ':' + cid))
        request = {'id': automation_id, 'name': baseline_id + '-' + cid,
                   'agent_workspace_id': agent_workspace_id, 'agent_id': agent_id, 'model': MODEL,
                   'instruction_text': row['instruction_text'], 'trigger': {'mode': 'api'},
                   'auth_policy': {'type': 'workspace_api_key'}, 'output_contract': {}, 'status': 'disabled'}
        cases.append({**row, 'automation_id': automation_id, 'automation_request': request})
    return {'schema_version': 1, 'baseline_id': baseline_id, 'environment': 'production',
            'endpoint': preflight.ENDPOINT, 'workspace_id': workspace_id, 'agent_id': agent_id,
            'agent_workspace_id': agent_workspace_id, 'model': MODEL, 'runner_commit': commit,
            'instruction_template': instruction_template,
            'case_count': len(cases), 'excluded': ['J2-126'], 'contract_sha256': contract_sha,
            'quality_comparison_eligible': False, 'cases': cases}


def write_plan(plan, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    storage.write_json(directory / 'build-plan.json', plan, exclusive=True)
    for row in plan['cases']:
        storage.write_json(directory / 'requests' / (row['case_id'] + '.disabled.json'),
                           row['automation_request'], exclusive=True)
    storage.write_json(directory / 'provision-state.json', {
        'schema_version': 1, 'baseline_id': plan['baseline_id'], 'contract_sha256': plan['contract_sha256'],
        'cases': [{'case_id': row['case_id'], 'state': 'not_created'} for row in plan['cases']]}, exclusive=True)


def validate_plan(plan):
    if (not valid_baseline_id(plan.get('baseline_id')) or plan.get('model') != MODEL
            or plan.get('case_count') != len(CASE_IDS) or not preflight.is_uuid(plan.get('workspace_id'))
            or not re.fullmatch(r'[a-f0-9]{40}', plan.get('runner_commit') or '')
            or not re.fullmatch(r'[a-f0-9]{64}', plan.get('contract_sha256') or '')):
        raise ValueError('invalid_kimi_baseline_plan')
    rows = {row['case_id']: row for row in plan['cases']}
    if set(rows) != set(CASE_IDS) or len(rows) != len(plan['cases']):
        raise ValueError('new_baseline_scope_mismatch')
    contract = {'schema_version': 1, 'workspace_id': plan['workspace_id'], 'agent_id': plan['agent_id'],
                'agent_workspace_id': plan['agent_workspace_id'], 'model': MODEL,
                'runner_commit': plan['runner_commit'], 'instruction_template': plan['instruction_template'],
                'cases': [{key: row[key] for key in ('case_id', 'case_sha256', 'domain', 'exclusive')}
                          for row in plan['cases']]}
    if storage.json_digest(contract) != plan['contract_sha256']:
        raise ValueError('new_baseline_contract_modified')
    for cid, row in rows.items():
        request = row['automation_request']
        expected_id = str(uuid.uuid5(uuid.NAMESPACE_URL, plan['contract_sha256'] + ':' + plan['baseline_id'] + ':' + cid))
        expected_instruction = plan['instruction_template'].format(
            repo_commit=plan['runner_commit'], case_id=cid, case_sha256=row['case_sha256'], model=MODEL)
        if (row['automation_id'] != expected_id or request.get('id') != expected_id
                or request.get('model') != MODEL or request.get('status') != 'disabled'
                or request.get('trigger') != {'mode': 'api'} or row['instruction_text'] != expected_instruction
                or request.get('instruction_text') != expected_instruction):
            raise ValueError('automation_contract_mismatch:' + cid)


def workflow_identity(resource):
    candidates = []
    for key in ('workflow_id', 'moi_workflow_id'):
        if resource.get(key):
            candidates.append(resource[key])
    for key in ('workflow', 'api_summary', 'dynamic_service'):
        nested = resource.get(key)
        if isinstance(nested, dict) and nested.get('workflow_id'):
            candidates.append(nested['workflow_id'])
        if key == 'workflow' and isinstance(nested, dict) and nested.get('id'):
            candidates.append(nested['id'])
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) != 1 or not preflight.is_uuid(candidates[0]):
        raise ValueError('workflow_identity_unverified')
    return candidates[0]


def write_baseline_inputs(plan, state, directory):
    if any(row['state'] != 'manifest_ready' for row in state['cases']):
        raise ValueError('provision_incomplete')
    resources = {row['case_id']: row for row in state['cases']}
    rows = []
    for case in plan['cases']:
        cid, observed = case['case_id'], resources[case['case_id']]
        rows.append({'case_id': cid, 'workflow_id': observed['workflow_id'], 'automation_id': case['automation_id'],
                     'historical_workflow_version_id': observed['published_version_id'],
                     'case_sha256': case['case_sha256'], 'scoring_policy': 'checkpoint_equal_v1',
                     'checkpoint_registry_sha256': case['case_sha256'], 'domain': case['domain'],
                     'exclusive': case['exclusive']})
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    manifest = {'baseline_id': plan['baseline_id'], 'environment': 'production', 'workspace_id': plan['workspace_id'],
                'model': MODEL, 'contract_sha256': plan['contract_sha256'], 'quality_comparison_eligible': False,
                'cases': rows}
    request = {'baseline_id': plan['baseline_id'], 'environment': 'production', 'action': 'suite_start',
               'model': MODEL, 'contract_sha256': plan['contract_sha256'], 'cases': list(CASE_IDS)}
    inventory = {'baseline_id': plan['baseline_id'], 'environment': 'production', 'workspace_id': plan['workspace_id'],
                 'model': MODEL, 'contract_sha256': plan['contract_sha256'], 'checked_at': state['completed_at'],
                 'cases': [{**row, 'expected_workflow_id': row['workflow_id'],
                            'published_version_id': row['historical_workflow_version_id'],
                            'published_version_status': 'published', 'automation_status': 'active'} for row in rows]}
    storage.write_json(directory / 'baseline-manifest.json', manifest, exclusive=True)
    storage.write_json(directory / 'next-batch-request-template.json', request, exclusive=True)
    storage.write_json(directory / 'live' / 'baseline-live-inventory.json', inventory, exclusive=True)


def provision_case(plan_dir, case_id, runner):
    """Advance one case. A lost create/enable receipt blocks that case forever."""
    plan_dir = Path(plan_dir)
    plan = load(plan_dir / 'build-plan.json')
    validate_plan(plan)
    if case_id not in CASE_IDS:
        raise ValueError('invalid_case_id')
    state_path = plan_dir / 'provision-state.json'
    state = load(state_path)
    if state.get('contract_sha256') != plan['contract_sha256'] or state.get('baseline_id') != plan['baseline_id']:
        raise ValueError('provision_scope_modified')
    case = next(row for row in plan['cases'] if row['case_id'] == case_id)
    observed = next(row for row in state['cases'] if row['case_id'] == case_id)
    case_dir = plan_dir / 'evidence' / case_id
    request = case['automation_request']

    if observed['state'] == 'not_created' and (case_dir / 'create-intent.json').exists():
        observed['state'] = 'create_unknown'
        storage.write_json(state_path, state)
    if observed['state'] == 'not_created':
        storage.write_json(case_dir / 'create-intent.json', request, exclusive=True)
        try:
            response = runner(['agent', 'resource-post', '--resource', 'agent-automation-tasks',
                               '--json-file', str(plan_dir / 'requests' / (case_id + '.disabled.json'))])
            receipt = value(response)
            if receipt.get('id') != case['automation_id'] or receipt.get('model') != MODEL:
                raise ValueError('create_identity_unverified')
            storage.write_json(case_dir / 'create-receipt.json', response, exclusive=True)
        except (OSError, ValueError, KeyError, TypeError):
            observed['state'] = 'create_unknown'
            storage.write_json(state_path, state)
            return {'event': 'create_unknown_no_retry', 'case_id': case_id}
        observed['state'] = 'created'
        storage.write_json(state_path, state)
    if observed['state'] == 'create_unknown':
        receipt_path = case_dir / 'create-receipt.json'
        if not receipt_path.is_file():
            return {'event': 'create_unknown_no_retry', 'case_id': case_id}
        if value(load(receipt_path)).get('id') != case['automation_id']:
            return {'event': 'create_unknown_no_retry', 'case_id': case_id}
        observed['state'] = 'created'
        storage.write_json(state_path, state)

    if observed['state'] == 'created' and (case_dir / 'enable-intent.json').exists():
        observed['state'] = 'enable_unknown'
        storage.write_json(state_path, state)
    if observed['state'] == 'created':
        enable = {'status': 'active'}
        storage.write_json(case_dir / 'enable-intent.json', enable, exclusive=True)
        try:
            response = runner(['agent', 'resource-patch', '--resource', 'agent-automation-tasks',
                               '--tail-path', '/' + case['automation_id'], '--json-file',
                               str(case_dir / 'enable-intent.json')])
            storage.write_json(case_dir / 'enable-receipt.json', response, exclusive=True)
        except (OSError, ValueError, KeyError, TypeError):
            observed['state'] = 'enable_unknown'
            storage.write_json(state_path, state)
            return {'event': 'enable_unknown_no_retry', 'case_id': case_id}
        observed['state'] = 'enabled'
        storage.write_json(state_path, state)
    if observed['state'] == 'enable_unknown':
        receipt_path = case_dir / 'enable-receipt.json'
        if not receipt_path.is_file():
            return {'event': 'enable_unknown_no_retry', 'case_id': case_id}
        observed['state'] = 'enabled'
        storage.write_json(state_path, state)

    if observed['state'] == 'enabled':
        resource = value(runner(['agent', 'resource-get', '--resource', 'agent-automation-tasks',
                                 '--tail-path', '/' + case['automation_id']]))
        if (resource.get('id') != case['automation_id'] or resource.get('status') != 'active'
                or resource.get('model') != MODEL or resource.get('instruction_text') != case['instruction_text']):
            raise ValueError('active_automation_contract_mismatch:' + case_id)
        wid = workflow_identity(resource)
        published = value(runner(['workflow', 'latest-published-version', '--workflow-id', wid]))
        version_id = published.get('id')
        if published.get('status') != 'published' or not preflight.is_uuid(version_id):
            raise ValueError('published_workflow_unverified:' + case_id)
        observed.update(state='manifest_ready', workflow_id=wid, published_version_id=version_id)
        storage.write_json(state_path, state)
        storage.write_json(case_dir / 'published-resource.json', {
            'automation': resource, 'published_version': published}, exclusive=True)
    if all(row['state'] == 'manifest_ready' for row in state['cases']):
        if 'completed_at' not in state:
            from datetime import datetime, timezone
            state['completed_at'] = datetime.now(timezone.utc).isoformat()
            storage.write_json(state_path, state)
        output = plan_dir / 'baseline'
        if not output.exists():
            write_baseline_inputs(plan, state, output)
    return {'event': 'automation_and_workflow_published', 'case_id': case_id,
            'workflow_id': observed['workflow_id'], 'published_version_id': observed['published_version_id']}


def cli_runner(workspace_id):
    def run(arguments):
        command = ['moi-cli', '-auth', 'moi', '-endpoint', preflight.ENDPOINT, '-o', '-no-interactive',
                   '-request-timeout', '90s', '-workspace-id', workspace_id, *arguments]
        try:
            result = subprocess.run(command, text=True, capture_output=True, timeout=100,
                                    env=preflight.production_cli_environment())
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('cli_transport_unknown') from None
        if result.returncode:
            raise ValueError('cli_call_rejected')
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            raise ValueError('cli_response_invalid') from None
        if not isinstance(payload, dict):
            raise ValueError('cli_response_invalid')
        return payload
    return run


def run_serial_batch(audit_path, state_path, *, step=driver.step, sleep=time.sleep, idle_seconds=5,
                     max_events=10000):
    state_path = Path(state_path)
    if not state_path.exists():
        driver.freeze(Path(audit_path), state_path)
    events = []
    for _ in range(max_events):
        state = driver.load(state_path)
        driver.validate_scope(state)
        result = step(state_path, allow_dispatch=True)
        events.append(result)
        event = result.get('event')
        if event == 'no_remaining_execution':
            return {'status': 'execution_complete' if result.get('execution_complete') else 'incomplete',
                    'events': events, 'summary': result}
        if event == 'execution_in_progress':
            sleep(idle_seconds)
            continue
        if event not in {'one_execution_admitted', 'terminal_execution_read_back'}:
            return {'status': 'blocked', 'events': events, 'summary': driver.summary(driver.load(state_path))}
    raise ValueError('batch_event_budget_exhausted')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    build = sub.add_parser('build')
    build.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    build.add_argument('--workspace-id', required=True)
    build.add_argument('--agent-id', required=True)
    build.add_argument('--agent-workspace-id', required=True)
    build.add_argument('--baseline-id')
    build.add_argument('--instruction-template-file', type=Path)
    build.add_argument('--output', type=Path, required=True)
    provision = sub.add_parser('provision-one')
    provision.add_argument('--plan-dir', type=Path, required=True)
    provision.add_argument('--case', required=True)
    run = sub.add_parser('run')
    run.add_argument('--audit', type=Path, required=True)
    run.add_argument('--state', type=Path, required=True)
    run.add_argument('--idle-seconds', type=int, default=5)
    args = parser.parse_args()
    if args.action == 'build':
        template = args.instruction_template_file.read_text() if args.instruction_template_file else DEFAULT_INSTRUCTION
        plan = build_plan(args.repo, args.workspace_id, args.agent_id, args.agent_workspace_id,
                          baseline_id=args.baseline_id, instruction_template=template)
        validate_plan(plan)
        write_plan(plan, args.output)
        result = {'baseline_id': plan['baseline_id'], 'case_count': plan['case_count'],
                  'model': plan['model'], 'contract_sha256': plan['contract_sha256']}
    elif args.action == 'provision-one':
        result = provision_case(args.plan_dir, args.case, cli_runner(load(args.plan_dir / 'build-plan.json')['workspace_id']))
    else:
        result = run_serial_batch(args.audit, args.state, idle_seconds=args.idle_seconds)
        result = {**result, 'events': len(result['events'])}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get('status') == 'blocked' or str(result.get('event', '')).endswith('no_retry') else 0


if __name__ == '__main__':
    raise SystemExit(main())
