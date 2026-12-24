"""Selected synthetic tests for an isolated CI runner. No business credentials."""
from importlib.metadata import version
import os
from pathlib import Path
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
PYTHON_CASES = [
    'test_worker_config_isolation.py', 'test_release_inventory.py', 'test_schema_inventory.py',
    'test_backup_headroom.py', 'test_backup_headroom_observer.py',
    'test_calibrate_x_utc_cost_v2.py', 'test_x_cost_ledger.py', 'test_x_budget_http.py',
    'test_rss_poll_deadline.py', 'test_youtube_monitor.py', 'test_youtube_access.py',
    'test_worker_type_isolation.py', 'test_worker_unexpected_retry.py',
    'test_autocare_successor.py', 'test_oa_attempt_recovery.py', 'test_receipt_identity.py',
    'test_oa_empty_claim.py', 'test_oa_draft_handoff.py', 'test_oa_cleanup_result.py',
    'test_oa_tokyo_observer.py', 'test_oa_maintenance_alerts.py',
    'test_oa_event_handoff.py', 'test_oa_event_history.py', 'test_oa_health.py', 'test_oa_monitor_observer.py',
    'test_tweet_model_outage.py', 'test_x_edit_guard.py', 'test_lock_protocol.py',
    'test_ops_gateway.py::test_unix_only_socket_ownership_mode_and_cleanup',
    'test_honorific_revision.py::test_blind_qa',
    'test_honorific_revision.py::test_revision_identity_and_cache',
]
NODE_CASES = ['tests/tweet_caption_binding.test.mjs', 'tests/rolling_contract.test.mjs', 'tests/oa_draft_evidence.test.mjs']
NODE_SYNTAX = [
    'adapters/receipt_card_shadow.mjs', 'adapters/browser_publisher.mjs', 'adapters/render_machine_official_relations.mjs',
    'adapters/oa_private_draft.mjs', 'adapters/replay_part_contract_v5.mjs',
]


def require(condition, code):
    if not condition:
        raise SystemExit(code)


def check_inputs():
    # Each role may legitimately ship a different yt-dlp. Refuse a test
    # image that would stop before exercising the owned mock transport.
    pins = (ROOT / 'requirements.lock').read_text(encoding='utf-8').splitlines()
    for package in ('yt-dlp', 'yt-dlp-ejs'):
        expected = [line for line in pins if line.startswith(package + '==')]
        require(expected == [package + '==' + version(package)], 'TEST_IMAGE_VERSION_MISMATCH: ' + package)
    for path in [*NODE_CASES, *NODE_SYNTAX, *('tests/' + s.split('::')[0] for s in PYTHON_CASES)]:
        require((ROOT / path).is_file(), 'MISSING_TEST_OR_SOURCE: ' + path)
    config = ROOT / 'config/hub.toml'
    require(not config.exists() and not config.is_symlink(), 'FRESH_CHECKOUT_REQUIRED')
    with config.open('xb') as target:
        target.write((ROOT / 'config/hub.example.toml').read_bytes())


def run():
    def invoke(*args):
        subprocess.run(args, cwd=ROOT, check=True)

    for path in NODE_SYNTAX:
        invoke('node', '--check', path)
    invoke('node', '--test', '--test-concurrency=1', *NODE_CASES)
    invoke(sys.executable, '-B', '-m', 'pytest', '-q', '-ra', '--tb=short',
           '-p', 'no:cacheprovider', '-p', 'pytest_timeout',
           *['tests/' + name for name in PYTHON_CASES])


if __name__ == '__main__':
    require(sys.platform == 'linux' and os.geteuid() != 0, 'UNPRIVILEGED_LINUX_REQUIRED')
    require(sys.version_info[:2] == (3, 12), 'PYTHON_312_REQUIRED')
    require(os.stat('/proc/self/ns/net').st_ino != int(os.environ['CI_PARENT_NETNS']) and
            {name for _,name in socket.if_nameindex()} == {'lo'}, 'NETWORK_ISOLATION_REQUIRED')
    require(os.environ.get('PYTEST_DISABLE_PLUGIN_AUTOLOAD') == '1', 'PLUGIN_ISOLATION_REQUIRED')
    check_inputs()
    run()
