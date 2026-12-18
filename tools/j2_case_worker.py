"""Run one pinned J2 case against production without changing model or workspace."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

try:
    from . import j2_fixed_workflow_preflight as preflight
    from . import j2_journal as storage
except ImportError:
    import j2_fixed_workflow_preflight as preflight
    import j2_journal as storage

MODEL = 'kimi-k3.1-pro'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', required=True)
    parser.add_argument('--expected-case-sha256', required=True)
    parser.add_argument('--expected-commit', required=True)
    parser.add_argument('--workspace-name', default='测试12')
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    if args.model != MODEL or not re.fullmatch(r'J2-[0-9]+', args.case):
        raise SystemExit('invalid_case_or_model')
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    raw = (repo / 'cases' / 'journey-2' / args.case / 'case.json').read_bytes()
    if commit != args.expected_commit or preflight.sha(raw) != args.expected_case_sha256:
        raise SystemExit('runner_or_case_identity_mismatch')
    if not args.workspace_name or args.workspace_name == 'journey-2':
        raise SystemExit('explicit_production_workspace_required')
    if os.environ.get('MOI_BASE_URL', '').rstrip('/') != preflight.ENDPOINT or not os.environ.get('MOI_PAT'):
        raise SystemExit('production_worker_credentials_unavailable')
    if args.work.exists() or args.out.exists() or args.receipt.exists():
        raise SystemExit('worker_output_already_exists')
    env = os.environ.copy()
    env.update(MOI_MODEL=MODEL, MOI_TARGET_WORKSPACE_NAME=args.workspace_name, MOI_ENVIRONMENT='production')
    command = [sys.executable, '-m', 'journey.batch', '--cases', json.dumps([args.case]),
               '--workspace', 'journey-2', '--work', str(args.work.resolve()), '--out', str(args.out.resolve())]
    completed = subprocess.run(command, cwd=repo, env=env)
    receipt = {'schema_version': 1, 'case_id': args.case, 'case_sha256': args.expected_case_sha256,
               'runner_commit': commit, 'workspace_name': args.workspace_name, 'model': MODEL,
               'exit_code': completed.returncode}
    storage.write_json(args.receipt, receipt, exclusive=True)
    print(json.dumps(receipt, ensure_ascii=False))
    return completed.returncode


if __name__ == '__main__':
    raise SystemExit(main())
