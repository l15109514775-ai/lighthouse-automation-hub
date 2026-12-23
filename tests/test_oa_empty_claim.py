"""Lost OA poll responses, with a synthetic worker and no external actions."""
import json
import uuid

import pytest

from test_oa_attempt_recovery import EMPTY, app


def empty_receipt(lane, attempt):
    return {"lane": lane, "attempt": attempt, "state": "empty"}


def step(app, lane):
    return {
        "draft": app.cycle,
        "dynamic": app.dynamic_cycle,
        "review": app.reviewed_cycle,
    }[lane]


@pytest.mark.parametrize("lane", EMPTY)
def test_lost_empty_claim_allows_one_new_poll_only_after_confirmation(app, lane):
    calls = []

    def rpc(action, attempt, **options):
        assert options == app.LANES[lane][0]
        if action == "recover":
            assert lane == "review"
            return {}
        assert app.journal(lane).read_text() == attempt
        calls.append((action, attempt))
        if len(calls) == 1:
            raise TimeoutError()
        if action == "lookup_attempt":
            return empty_receipt(lane, attempt)
        assert action == "claim"
        return EMPTY[lane]

    app.rpc = rpc
    with pytest.raises(TimeoutError):
        step(app, lane)()
    old = app.journal(lane).read_text()
    step(app, lane)()
    assert [c[0] for c in calls] == ["claim", "lookup_attempt", "claim"]
    assert calls[0][1] == calls[1][1] == old
    assert calls[2][1] != old
    assert not app.journal(lane).exists()


@pytest.mark.parametrize("lane", EMPTY)
@pytest.mark.parametrize("state", ["not_found", "ambiguous", "busy", "expired", "unknown", "empty"])
def test_bare_or_uncertain_receipt_never_starts_another_request(app, lane, state):
    attempt = str(uuid.uuid4())
    app.durable(app.journal(lane), attempt)
    calls = []

    def rpc(action, key, **options):
        assert key == attempt and options == app.LANES[lane][0]
        calls.append(action)
        return {"state": state, "attempt": key}

    app.rpc = rpc
    for _ in range(4):
        with pytest.raises(app.HubError, match="OA_CLAIM_LOOKUP_UNRESOLVED"):
            step(app, lane)()
        assert app.journal(lane).read_text() == attempt
    assert calls == ["lookup_attempt"] * 4


@pytest.mark.parametrize("lane", EMPTY)
@pytest.mark.parametrize("change", ["wrong_lane", "wrong_attempt", "unknown_job", "malformed_id"])
def test_inconsistent_proofs_keep_the_intent(app, lane, change):
    attempt = str(uuid.uuid4())
    app.durable(app.journal(lane), attempt)
    result = empty_receipt(lane, attempt)
    if change == "wrong_lane":
        result["lane"] = next(x for x in EMPTY if x != lane)
    if change == "wrong_attempt":
        result["attempt"] = str(uuid.uuid4())
    if change == "unknown_job":
        result["id"] = str(uuid.uuid4())
    if change == "malformed_id":
        result.update(state=app.LANES[lane][1], id="invalid-id")

    def rpc(action, key, **options):
        assert (action, key) == ("lookup_attempt", attempt)
        return result

    app.rpc = rpc
    with pytest.raises(app.HubError, match="OA_CLAIM_LOOKUP_UNRESOLVED"):
        step(app, lane)()
    assert app.journal(lane).read_text() == attempt


@pytest.mark.parametrize("lane", EMPTY)
def test_empty_proof_cannot_release_a_lane_with_local_pending_evidence(app, lane):
    attempt = str(uuid.uuid4())
    app.durable(app.journal(lane), attempt)
    ident = str(uuid.uuid4())
    folder = (app.STATE / "dynamic" if lane == "dynamic" else app.STATE) / ident
    folder.mkdir(parents=True)
    name = {"dynamic": "pending", "draft": "pending.json", "review": "publication-pending.json"}[lane]
    content = json.dumps({"id": ident, "attempt": attempt}) if lane == "draft" else attempt
    app.durable(folder / name, content)

    def rpc(action, key, **options):
        assert (action, key) == ("lookup_attempt", attempt)
        return empty_receipt(lane, attempt)

    app.rpc = rpc
    with pytest.raises(app.HubError, match="OA_CLAIM_RECEIPT_CONFLICT"):
        step(app, lane)()
    assert app.journal(lane).read_text() == attempt and (folder / name).read_text() == content
