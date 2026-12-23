"""Budget advisories must not change the result of a verified cloud backup."""
from datetime import datetime
import json
import pytest
from services.hub.observer_snapshot_v1 import backup_headroom, CN
from services.hub.observer_mcp_v1 import Snapshot, current_incidents
from test_observer_mcp_v1 import snapshot

NOW = int(datetime(2026,12,23,13,0,tzinfo=CN).timestamp())


def sample():
    return dict(as_of=NOW, month='2026-12', status='warning', code='BACKUP_BUDGET_LOW',
                remaining_runs=8, daily_remaining=43, monthly_remaining=60,
                typical_requests=7, preflight_requests=8, projected_remaining=4,
                preflight_margin=3, extra_run_margin=-5, first_blocked_day=None,
                conservative_blocked_day='2026-12-31', unrelated='DO_NOT_PROJECT',
                bytes=dict(monthly_remaining=5000000000, projected_remaining=4000000000,
                           preflight_margin=3990000000, extra_run_margin=3890000000,
                           first_blocked_day=None,conservative_blocked_day=None))


def evaluate(tmp_path, raw):
    path=tmp_path/'headroom.json'
    path.write_text(json.dumps(raw),encoding='utf8')
    data = snapshot(NOW)
    data['backup'].update(status='verified', headroom=backup_headroom(path,NOW))
    public=Snapshot.model_validate(data).model_dump()
    assert public['backup']['status']=='verified' and 'DO_NOT_PROJECT' not in str(public)
    return public['backup']['headroom'], [x for x in current_incidents(public) if x['scope'].startswith('backup')]


def test_budget_forecast_separate_from_backup(tmp_path):
    budget, issues=evaluate(tmp_path,sample())
    assert budget['monthly_remaining']==60 and budget['extra_run_margin']==-5
    assert len(issues)==1 and issues[0]['code']=='BACKUP_BUDGET_LOW'
    assert issues[0]['scope']=='backup_budget' and issues[0]['severity']=='warning'
    assert issues[0]['budget']['conservative_blocked_day']=='2026-12-31'


@pytest.mark.parametrize('change', [
    {'as_of': NOW-901}, {'as_of': NOW+1}, {'month':'2026-11'}, {'code':'DO_NOT_PROJECT'},
    {'remaining_runs':True}, {'first_blocked_day':'2026-12-45'}, {'bytes':{}},
])
def test_unknown_does_not_silently_clear_warning(tmp_path,change):
    budget, issues=evaluate(tmp_path, dict(sample(),**change))
    assert budget['status']=='unknown' and len(issues)==1


def test_in_progress_is_not_another_backup_failure(tmp_path):
    budget, issues=evaluate(tmp_path, dict(sample(),operation_open=True))
    assert budget['code']=='BACKUP_BUDGET_OPERATION_OPEN' and issues==[]


def test_legacy_readers_allow_missing_headroom():
    item=Snapshot.model_validate(snapshot(NOW)).model_dump()
    assert item['backup']['headroom'] is None
    assert not any(x['scope']=='backup_budget' for x in current_incidents(item))