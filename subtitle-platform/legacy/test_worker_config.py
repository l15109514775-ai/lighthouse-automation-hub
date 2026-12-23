"""Check both old and current worker settings offline. No service is contacted."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'worker'))
if sys.platform == 'win32':
    # Import billing on Windows for settings-only tests. Fail if a lock is ever used.
    sys.modules['fcntl'] = types.SimpleNamespace(
        LOCK_EX=2, LOCK_UN=8, flock=Mock(side_effect=AssertionError('no persistence')))
with patch.dict(os.environ, {'SUBTITLE_GATEWAY_HOST': 'fixture.example.invalid'}):
    import platform_worker as platform

CURRENT = 'SUBTITLE_PLATFORM_TOKEN'
LEGACY = 'SUBTITLE_API_WORKER_TOKEN'
RPC = 'SUBTITLE_API_WORKER_RPC'
GATEWAY = 'SUBTITLE_PLATFORM_GATEWAY_KEY'
OWNED = 'owned-test-identity'


class WorkerConfig(unittest.TestCase):
    def test_check_only_never_contacts_provider_or_prints_identity(self):
        for names in ((), (CURRENT,), (LEGACY,), (CURRENT, LEGACY)):
            with self.subTest(names=names), patch.dict(os.environ, dict.fromkeys(names, OWNED), clear=True):
                result = StringIO()
                with patch.object(platform, 'opener', side_effect=AssertionError('offline')), redirect_stdout(result):
                    self.assertEqual(platform.main([]), 0)
                self.assertNotIn(OWNED, result.getvalue())
                output = json.loads(result.getvalue())
                self.assertEqual(output['platform_identity_present'], bool(names))
                self.assertFalse(output['request_sent'])

    def test_conflicting_identities_refused_without_logging_values(self):
        for other in ('', 'other-test-identity'):
            env = {CURRENT: OWNED, LEGACY: other, GATEWAY: 'gateway-placeholder'}
            with self.subTest(empty=not other), patch.dict(os.environ, env, clear=True):
                result = StringIO()
                with patch.object(platform, 'opener', side_effect=AssertionError('offline')), redirect_stdout(result):
                    with self.assertRaises(platform.WorkerIdentityConflict):
                        platform.Client()
                    self.assertEqual(platform.main([]), 1)
                self.assertNotIn(OWNED, result.getvalue())
                self.assertNotIn('other-test-identity', result.getvalue())
                self.assertEqual(json.loads(result.getvalue())['error_type'], 'WorkerIdentityConflict')

    def test_rpc_selection_and_legacy_capability_do_not_change_contract(self):
        for endpoint in ('st_cloud_worker_call', 'st_api_worker_call'):
            http = Mock()
            response = BytesIO(b'{"state":"no_job"}')
            response.status = 200
            http.open.return_value = response
            env = {LEGACY: OWNED, GATEWAY: 'gateway-placeholder'}
            if endpoint != 'st_cloud_worker_call':
                env[RPC] = endpoint
            with self.subTest(endpoint=endpoint), patch.dict(os.environ, env, clear=True), \
                 patch.object(platform, 'opener', return_value=http):
                client = platform.Client()
                client.call('claim', '00000000-0000-4000-8000-000000000001')
                http.open.assert_called_once()
                req = http.open.call_args.args[0]
                self.assertEqual(req.full_url, 'https://' + platform.HOST + '/v1/rdb/rest/rpc/' + endpoint)
                self.assertEqual(req.get_header('Authorization'), 'Bearer gateway-placeholder')
                self.assertEqual(json.loads(req.data)['p_key'], OWNED)
                self.assertEqual(json.loads(req.data)['p_payload']['workflow_version'], 'per-job-v1')
                os.environ[CURRENT] = 'changed-identity'
                with self.assertRaises(platform.WorkerIdentityConflict):
                    client.call('heartbeat')
                http.open.assert_called_once()

    def test_unknown_rpc_and_invalid_identity_stop_before_http(self):
        for setting in ({RPC: ''}, {RPC: 'invalid'}, {LEGACY: '  '}, {LEGACY: ''}):
            env = {LEGACY: OWNED, GATEWAY: 'gateway-placeholder', **setting}
            with self.subTest(setting=setting), patch.dict(os.environ, env, clear=True), \
                 patch.object(platform, 'opener', side_effect=AssertionError('offline')):
                with self.assertRaises(platform.ConfigurationMissing):
                    platform.Client()


if __name__ == '__main__':
    unittest.main()
