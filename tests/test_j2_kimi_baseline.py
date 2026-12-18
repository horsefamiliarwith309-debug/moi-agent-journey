import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from journey import catalog, hello
from tools import j2_fixed_workflow_driver as driver
from tools import j2_fixed_workflow_preflight as preflight
from tools import j2_journal as storage
from tools import j2_kimi_baseline as baseline

REPO = Path(__file__).resolve().parents[1]
WORKSPACE = str(UUID(int=999))
AGENT_WORKSPACE = str(UUID(int=998))


def uid(number):
    return str(UUID(int=number))


class FakeProduction:
    def __init__(self, plan):
        self.plan = plan
        self.by_automation = {row['automation_id']: row for row in plan['cases']}
        self.resources = {}
        self.versions = {row['case_id']: uid(3000 + index) for index, row in enumerate(plan['cases'], 1)}
        self.calls = []
        self.fail_create = set()

    def __call__(self, arguments):
        self.calls.append(arguments)
        domain, operation = arguments[:2]
        if (domain, operation) == ('agent', 'resource-post'):
            request = json.loads(Path(arguments[arguments.index('--json-file') + 1]).read_text())
            case = self.by_automation[request['id']]
            if case['case_id'] in self.fail_create:
                raise ValueError('injected_unknown_create')
            resource = {**request, 'workflow_id': uid(1000 + self.plan['cases'].index(case) + 1)}
            self.resources[case['case_id']] = resource
            return {'Value': resource}
        if (domain, operation) == ('agent', 'resource-patch'):
            automation_id = arguments[arguments.index('--tail-path') + 1].lstrip('/')
            case = self.by_automation[automation_id]
            resource = self.resources[case['case_id']]
            resource['status'] = 'active'
            return {'Value': resource}
        if (domain, operation) == ('agent', 'resource-get'):
            automation_id = arguments[arguments.index('--tail-path') + 1].lstrip('/')
            case = self.by_automation[automation_id]
            return {'Value': self.resources[case['case_id']]}
        if (domain, operation) == ('workflow', 'latest-published-version'):
            wid = arguments[arguments.index('--workflow-id') + 1]
            case = next(row for row in self.plan['cases'] if self.resources[row['case_id']]['workflow_id'] == wid)
            return {'id': self.versions[case['case_id']], 'status': 'published'}
        raise AssertionError('unexpected production operation: ' + ' '.join(arguments))


class KimiBaselineTests(unittest.TestCase):
    def make_plan(self, root):
        plan = baseline.build_plan(REPO, WORKSPACE, 'j2-kimi-runner', AGENT_WORKSPACE)
        baseline.validate_plan(plan)
        directory = Path(root) / 'plan'
        baseline.write_plan(plan, directory)
        return plan, directory

    def test_plan_is_deterministic_111_and_kimi_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, directory = self.make_plan(tmp)
            self.assertEqual(plan['case_count'], 111)
            self.assertEqual(plan['cases'][0]['case_id'], 'J2-01')
            self.assertEqual(plan['cases'][-1]['case_id'], 'J2-111')
            self.assertNotIn('J2-126', {row['case_id'] for row in plan['cases']})
            self.assertEqual(plan['model'], 'kimi-k3.1-pro')
            self.assertEqual(plan['baseline_id'], baseline.build_plan(
                REPO, WORKSPACE, 'j2-kimi-runner', AGENT_WORKSPACE)['baseline_id'])
            self.assertEqual(len(list((directory / 'requests').glob('*.json'))), 111)
            for row in plan['cases']:
                self.assertEqual(row['automation_request']['model'], baseline.MODEL)
                self.assertEqual(row['automation_request']['status'], 'disabled')
                self.assertIn('--model kimi-k3.1-pro', row['instruction_text'])
            changed = copy.deepcopy(plan)
            changed['cases'][0]['automation_request']['model'] = 'deepseek-v4.1-flash'
            with self.assertRaisesRegex(ValueError, 'automation_contract_mismatch'):
                baseline.validate_plan(changed)
            changed = copy.deepcopy(plan)
            changed['cases'][0]['case_sha256'] = '0' * 64
            with self.assertRaisesRegex(ValueError, 'new_baseline_contract_modified'):
                baseline.validate_plan(changed)

    def test_model_and_target_workspace_overrides(self):
        with patch.dict(os.environ, {'MOI_MODEL': baseline.MODEL, 'MOI_TARGET_WORKSPACE_NAME': '测试12'}):
            self.assertEqual(catalog.load_case('J2-01')['model'], baseline.MODEL)
            with patch.object(hello, 'discover_workspace', return_value='root') as discover:
                client = type('FakeClient', (), {})()
                client.product = lambda *_: {'items': [{'source_ref': 'agent-zero-builder', 'id': 'momo',
                                                       'workspace_id': WORKSPACE, 'status': 'active'}], 'total': 1}
                hello.discover(client, 'journey-2')
                self.assertEqual(discover.call_args.args[1], '测试12')
        with patch.dict(os.environ, {'MOI_MODEL': 'bad model'}):
            with self.assertRaisesRegex(ValueError, 'invalid_model_override'):
                catalog.load_case('J2-01')

    def test_unknown_create_never_retries_and_exact_receipt_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, directory = self.make_plan(tmp)
            fake = FakeProduction(plan)
            fake.fail_create.add('J2-01')
            first = baseline.provision_case(directory, 'J2-01', fake)
            second = baseline.provision_case(directory, 'J2-01', fake)
            self.assertEqual(first['event'], 'create_unknown_no_retry')
            self.assertEqual(second['event'], 'create_unknown_no_retry')
            self.assertEqual(sum(call[:2] == ['agent', 'resource-post'] for call in fake.calls), 1)
            case = plan['cases'][0]
            resource = {**case['automation_request'], 'workflow_id': uid(1001)}
            fake.resources['J2-01'] = resource
            storage.write_json(directory / 'evidence' / 'J2-01' / 'create-receipt.json', {'Value': resource})
            result = baseline.provision_case(directory, 'J2-01', fake)
            self.assertEqual(result['event'], 'automation_and_workflow_published')
            self.assertEqual(sum(call[:2] == ['agent', 'resource-post'] for call in fake.calls), 1)

    def test_existing_create_intent_without_receipt_blocks_before_any_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, directory = self.make_plan(tmp)
            case = plan['cases'][0]
            storage.write_json(directory / 'evidence' / 'J2-01' / 'create-intent.json', case['automation_request'])
            fake = FakeProduction(plan)
            result = baseline.provision_case(directory, 'J2-01', fake)
            self.assertEqual(result['event'], 'create_unknown_no_retry')
            self.assertFalse(fake.calls)

    def test_full_offline_provision_preflight_and_exact_execution_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, directory = self.make_plan(tmp)
            fake = FakeProduction(plan)
            for cid in baseline.CASE_IDS:
                result = baseline.provision_case(directory, cid, fake)
                self.assertEqual(result['event'], 'automation_and_workflow_published')
            self.assertFalse(any(call[:2] == ['workflow', 'run'] for call in fake.calls))
            inputs = directory / 'baseline'
            data = preflight.plan(inputs, inputs / 'next-batch-request-template.json',
                                  inputs / 'live' / 'baseline-live-inventory.json', REPO,
                                  baseline_id=plan['baseline_id'], runner_commit=plan['runner_commit'], model=baseline.MODEL)
            self.assertEqual(data['contract_sha256'], plan['contract_sha256'])

            resources = {row['case_id']: fake.resources[row['case_id']] for row in plan['cases']}
            by_workflow = {row['workflow_id']: cid for cid, row in resources.items()}
            by_automation = {row['id']: cid for cid, row in resources.items()}

            def read(workspace, domain, operation, *args):
                self.assertEqual(workspace, WORKSPACE)
                if operation == 'latest-published-version':
                    cid = by_workflow[args[1]]
                    return 'read_ok', {'id': fake.versions[cid], 'status': 'published'}
                if (domain, operation) == ('agent', 'resource-get'):
                    cid = by_automation[args[-1].lstrip('/')]
                    return 'read_ok', {'Value': resources[cid]}
                if operation in {'get-run', 'get-run-result'}:
                    wid, execution_id = args[1], args[3]
                    cid = by_workflow[wid]
                    row = {'workflow_id': wid, 'execution_id': execution_id, 'status': 'completed'}
                    if operation == 'get-run':
                        return 'read_ok', {'execution': {**row, 'moi_workflow_version_id': fake.versions[cid]}}
                    return 'read_ok', {'result': {**row, 'case_result': '{}'}}
                raise AssertionError(operation)

            live = preflight.audit_live(data, read=read, get_version=lambda: 'production-v1')
            self.assertEqual(live['status'], 'ready_for_small_batch')
            data['live'] = live
            audit_path = Path(tmp) / 'audit.json'
            audit_path.write_text(json.dumps(data))
            state_path = Path(tmp) / 'state.json'
            started = {}

            def submit(workspace, wid):
                self.assertNotIn(wid, started)
                execution_id = uid(5000 + len(started) + 1)
                started[wid] = execution_id
                return {'workflow_run': {'workflow_id': wid, 'execution_id': execution_id}}

            def step(path, allow_dispatch):
                return driver.step(path, allow_dispatch=allow_dispatch, get_version=lambda: 'production-v1',
                                   read=read, submit=submit)

            result = baseline.run_serial_batch(audit_path, state_path, step=step, sleep=lambda _: None)
            self.assertEqual(result['status'], 'execution_complete')
            self.assertEqual(len(started), 111)
            self.assertEqual(result['summary']['model'], baseline.MODEL)
            self.assertEqual(result['summary']['counts'], {'result_read_back': 111})
            self.assertFalse(result['summary']['quality_complete'])
            final = driver.load(state_path)
            for row in final['cases']:
                self.assertEqual(row['execution_id'], started[row['workflow_id']])
                receipt = state_path.with_suffix('.evidence') / row['case_id'] / 'submission-receipt.json'
                terminal = state_path.with_suffix('.evidence') / row['case_id'] / 'terminal-result.json'
                self.assertTrue(receipt.is_file())
                self.assertTrue(terminal.is_file())


if __name__ == '__main__':
    unittest.main()
