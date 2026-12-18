"""Audit the frozen J2-111 scope and existing fixed Workflows. Never dispatch a run."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.request
import uuid

ENDPOINT = 'https://moi.matrixorigin.cn/newmoi'
BASELINE_ID = 'j2-baseline111-v1'
CASE_COUNT = 111
RUNNER = '48b44407e4f5bbe3a18c013c1e727d7145c91089'


def read_json(path):
    return json.loads(path.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def is_uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (AttributeError, TypeError, ValueError):
        return False


def by_case(rows):
    result = {}
    for row in rows:
        case = row['case_id']
        if not re.fullmatch(r'J2-[0-9]+', case) or case == 'J2-126' or case in result:
            raise ValueError('invalid_or_repeated_case:' + case)
        result[case] = row
    return result


def plan(baseline, template, inventory, repo, *, baseline_id=BASELINE_ID, runner_commit=RUNNER, model=None):
    defp = baseline / 'baseline-manifest.json'
    manifest, request, historical = map(read_json, (defp, template, inventory))
    if (not re.fullmatch(r'[a-z0-9][a-z0-9-]{2,127}', baseline_id)
            or not re.fullmatch(r'[a-f0-9]{40}', runner_commit)
            or (model is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', model))):
        raise ValueError('invalid_baseline_selector')
    if (manifest.get('baseline_id') != baseline_id or manifest.get('environment') != 'production'
            or not is_uuid(manifest.get('workspace_id')) or request.get('environment') != 'production'
            or request.get('action') != 'suite_start' or historical.get('environment') != 'production'
            or historical.get('workspace_id') != manifest['workspace_id']):
        raise ValueError('invalid_baseline_identity')
    if model is not None:
        contract = manifest.get('contract_sha256')
        if (any(item.get('model') != model for item in (manifest, request, historical))
                or not re.fullmatch(r'[a-f0-9]{64}', contract or '')
                or request.get('contract_sha256') != contract or historical.get('contract_sha256') != contract
                or request.get('baseline_id') != baseline_id or historical.get('baseline_id') != baseline_id):
            raise ValueError('model_or_contract_identity_mismatch')
    baseline_cases, resources = by_case(manifest['cases']), by_case(historical['cases'])
    order = request['cases']
    if len(order) != CASE_COUNT or len(set(order)) != CASE_COUNT or set(order) != set(baseline_cases) or set(order) != set(resources):
        raise ValueError('frozen_111_scope_mismatch')
    rows = []
    for case in order:
        row, resource = baseline_cases[case], resources[case]
        workflow = row['workflow_id']
        relative = 'cases/journey-2/' + case + '/case.json'
        frozen = subprocess.check_output(['git', 'show', runner_commit + ':' + relative], cwd=repo)
        local = (repo / relative).read_bytes()
        if (not is_uuid(workflow) or resource.get('expected_workflow_id') != workflow or
                not resource.get('automation_id') or not is_uuid(resource.get('published_version_id')) or
                resource.get('published_version_status') != 'published' or resource.get('automation_status') != 'active' or
                not re.fullmatch(r'[a-f0-9]{64}', row.get('checkpoint_registry_sha256') or '') or
                row.get('scoring_policy') != 'checkpoint_equal_v1'):
            raise ValueError('resource_or_scoring_identity_mismatch:' + case)
        if local != frozen:
            raise ValueError('case_definition_changed:' + case)
        domain = row.get('domain')
        if not isinstance(domain, str) or not re.fullmatch(r'[a-z][a-z0-9_]*', domain):
            raise ValueError('case_domain_unverified:' + case)
        definition = json.loads(frozen)
        exclusive = domain == 'knowledge' or definition.get('persistent_conversation') is not None or definition.get('executor') == 'persistent'
        rows.append({'case_id': case, 'workflow_id': workflow, 'automation_id': resource['automation_id'],
                     'historical_workflow_version_id': resource['published_version_id'],
                     'case_sha256': sha(frozen), 'scoring_policy': row['scoring_policy'],
                     'checkpoint_registry_sha256': row['checkpoint_registry_sha256'],
                     'domain': domain, 'exclusive': exclusive})
    if len({r['workflow_id'] for r in rows}) != CASE_COUNT or len({r['automation_id'] for r in rows}) != CASE_COUNT:
        raise ValueError('duplicate_workflow_or_automation')
    return {'baseline_id': baseline_id, 'workspace_id': manifest['workspace_id'], 'endpoint': ENDPOINT,
            'runner_commit_checked_for_case_files': runner_commit, 'case_count': len(rows), 'excluded': ['J2-126'],
            'model': manifest.get('model'), 'contract_sha256': manifest.get('contract_sha256'),
            'historical_inventory_checked_at': historical.get('checked_at'),
            'historical_quality_comparison_eligible': manifest['quality_comparison_eligible'],
            'input_sha256': {'baseline': sha(defp.read_bytes()), 'request': sha(template.read_bytes()),
                             'inventory': sha(inventory.read_bytes())}, 'cases': rows, 'production_runs_started': 0}


def version():
    with urllib.request.urlopen(ENDPOINT + '/system/versions', timeout=15) as response:
        values = json.load(response)['data']['backend_components']
    versions = {row.get('version') for row in values}
    if len(versions) != 1 or not all(isinstance(v, str) and v for v in versions):
        raise ValueError('production_runtime_version_not_uniform')
    return versions.pop()


def production_cli_environment():
    # A Codex worktree can inherit QA credentials. Only use the Astra production
    # session; do not pass QA identity or target overrides to a production call.
    return {key: value for key, value in os.environ.items() if key not in {
        'MOI_API_KEY', 'MOI_PAT', 'MOI_BASE_URL', 'MOI_WORKSPACE_ID', 'MOI_ENDPOINT',
        'MOI_RUNTIME_AUTHORIZATION',
    }}


def read_cli(workspace, *args):
    try:
        result = subprocess.run(['moi-cli', '-auth', 'moi', '-endpoint', ENDPOINT, '-o', '-no-interactive',
                                 '-request-timeout', '15s', '-workspace-id', workspace, *args],
                                text=True, capture_output=True, timeout=25, env=production_cli_environment())
    except FileNotFoundError:
        return 'cli_not_available', None
    except subprocess.TimeoutExpired:
        return 'read_timeout', None
    if result.returncode:
        # Do not put raw response or authentication output in the audit.
        reason = 'authentication_required' if 'MOI credential unavailable' in result.stderr else 'read_rejected'
        return reason, None
    try:
        value = json.loads(result.stdout)
        if isinstance(value, dict):
            return 'read_ok', value
    except ValueError:
        pass
    return 'invalid_read_response', None


def inspect(workspace, row, read=read_cli, expected_model=None):
    automation_id, workflow_id = row['automation_id'], row['workflow_id']
    status, published = read(workspace, 'workflow', 'latest-published-version', '--workflow-id', workflow_id)
    if status != 'read_ok':
        return {'case_id': row['case_id'], 'state': status}
    if published.get('status') != 'published' or not is_uuid(published.get('id')):
        return {'case_id': row['case_id'], 'state': 'workflow_not_published'}
    if published['id'] != row['historical_workflow_version_id']:
        return {'case_id': row['case_id'], 'state': 'workflow_version_changed_requires_review',
                'published_version_id': published['id']}
    status, raw = read(workspace, 'agent', 'resource-get', '--resource', 'agent-automation-tasks',
                       '--tail-path', '/' + automation_id)
    if status != 'read_ok':
        return {'case_id': row['case_id'], 'state': status}
    automation = raw.get('Value', raw)
    if not isinstance(automation, dict) or automation.get('id') != automation_id or automation.get('status') != 'active':
        return {'case_id': row['case_id'], 'state': 'automation_not_active_or_mismatched'}
    if expected_model is not None and automation.get('model') != expected_model:
        return {'case_id': row['case_id'], 'state': 'automation_model_mismatch'}
    return {'case_id': row['case_id'], 'state': 'ready', 'published_version_id': published['id']}


def audit_live(data, read=read_cli, get_version=version):
    cases, workspace = data['cases'], data['workspace_id']
    before = get_version()
    expected_model = data.get('model')
    first = inspect(workspace, cases[0], read, expected_model=expected_model)
    if first['state'] != 'ready':
        return {'status': 'blocked_on_first_read', 'version_before': before, 'ready': 0, 'checked': 1,
                'not_run': len(cases) - 1, 'rows': [first]}
    rows = [first]
    # Only admit a small read wave at a time. If auth expires unexpectedly,
    # an already-queued inventory must not make a hundred unauthorized calls.
    with ThreadPoolExecutor(max_workers=3) as pool:
        for offset in range(1, len(cases), 3):
            wave = list(pool.map(lambda row: inspect(workspace, row, read, expected_model=expected_model),
                                 cases[offset:offset + 3]))
            rows.extend(wave)
            if any(row['state'] == 'authentication_required' for row in wave):
                return {'status': 'blocked_during_inventory_authentication', 'version_before': before,
                        'ready': sum(row['state'] == 'ready' for row in rows), 'checked': len(rows),
                        'not_run': len(cases) - len(rows), 'rows': rows}
    after = get_version()
    ready = sum(row['state'] == 'ready' for row in rows)
    status = 'version_drift' if before != after else 'ready_for_small_batch' if ready == len(cases) else 'not_ready'
    return {'status': status, 'version_before': before, 'version_after': after, 'ready': ready,
            'checked': len(rows), 'not_run': 0, 'rows': rows}


def write_report(path, data):
    path.mkdir(parents=True, exist_ok=False)
    (path / 'audit.json').write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
    esc = lambda text: html.escape(str(text), quote=True)
    live = data['live']
    states = {row['case_id']: row['state'] for row in live.get('rows', [])}
    rows = ''.join('<tr><td>{}</td><td><code>{}</code></td><td>{}</td></tr>'.format(
        esc(row['case_id']), esc(row['workflow_id']), esc(states.get(row['case_id'], 'NOT RUN')))
        for row in data['cases'])
    page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>J2 111 条可行性预检</title><style>body{{max-width:920px;margin:3rem auto;padding:0 1rem;font:16px/1.6 system-ui}}table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;text-align:left;padding:.55rem}}code{{overflow-wrap:anywhere}}</style>
<h1>J2 · 111 条可行性预检</h1><p><strong>仅只读预检，不是生产运行结果。</strong> 新启动 execution：0。</p>
<ul><li>冻结范围：{data['case_count']} 条，排除 J2-126；本地 case 文件与固定 runner 一致。</li>
<li>线上：{esc(live['status'])}，已检查 {live.get('checked', 0)}，就绪 {live.get('ready', 0)}，未查 {live.get('not_run', data['case_count'])}。</li>
<li>生产版本（预检开始）：{esc(live.get('version_before', '未读取'))}。</li>
<li>历史清单仅用于确定测试范围，不能用作单版本质量对照。</li></ul><p><a href="audit.json" download>下载预检 JSON</a></p>
<table><thead><tr><th>用例</th><th>固定 Workflow</th><th>生产只读状态</th></tr></thead><tbody>{rows}</tbody></table></html>'''
    (path / 'index.html').write_text(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-dir', type=Path, required=True)
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--baseline-id', default=BASELINE_ID)
    parser.add_argument('--runner-commit', default=RUNNER)
    parser.add_argument('--model')
    args = parser.parse_args()
    base = args.baseline_dir
    data = plan(base, base / 'next-batch-request-template.json', base / 'live/baseline-live-inventory.json', args.repo,
                baseline_id=args.baseline_id, runner_commit=args.runner_commit, model=args.model)
    data['checked_at'] = datetime.now(timezone.utc).isoformat()
    if args.live:
        try:
            data['live'] = audit_live(data)
        except (OSError, ValueError, KeyError) as error:
            data['live'] = {'status': 'version_or_transport_unverified', 'failure_type': type(error).__name__,
                            'checked': 0, 'not_run': data['case_count']}
    else:
        data['live'] = {'status': 'not_requested', 'checked': 0, 'not_run': data['case_count']}
    write_report(args.output, data)
    print(json.dumps({'case_count': data['case_count'], 'live': data['live'], 'production_runs_started': 0}, indent=2))
    return 2 if args.live and data['live']['status'] != 'ready_for_small_batch' else 0


if __name__ == '__main__':
    raise SystemExit(main())
