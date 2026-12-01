import pytest

from nightshift.engine.ci_rerun import (
    AmbiguousTarget, GuardRefused, RerunError, RerunGuard, TargetNotFound,
    job_name_for_project, rerun_job, resolve_rerun_target, wait_for_job,
)
from nightshift.store import Store


class FakeCircle:
    project_slug = "gh/acme/app"

    def __init__(self, responses):
        self.responses = responses
        self.posts = []

    def get(self, path):
        value = self.responses[path]
        if isinstance(value, list):
            return value.pop(0) if len(value) > 1 else value[0]
        return value

    def post(self, path, body):
        self.posts.append((path, body))
        return {"workflow_id": "d"}


def fixtures():
    return {
        "/project/gh/acme/app/pipeline": {"items": [{"id": "a", "vcs": {"revision": "old"}}], "next_page_token": "next"},
        "/project/gh/acme/app/pipeline?page-token=next": {"items": [{"id": "b", "vcs": {"revision": "head"}}]},
        "/pipeline/b": {"id": "b", "vcs": {"revision": "head"}},
        "/pipeline/b/workflow": {"items": [{"id": "c"}]},
        "/workflow/c/job": {"items": [{"id": "d", "name": "ui-contract", "status": "success"}]},
    }


def test_exact_sha_pagination_and_post():
    client = FakeCircle(fixtures())
    workflow, job = resolve_rerun_target("head", "ui-contract", client)
    assert (workflow, job) == ("c", "d")
    assert rerun_job(client, workflow, job) == {"workflow_id": "d"}
    assert client.posts == [("/workflow/c/rerun", {"jobs": ["d"]})]


def test_rejects_stale_missing_and_ambiguous():
    data = fixtures()
    data["/pipeline/b"]["vcs"] = {"revision": "old"}
    with pytest.raises(TargetNotFound):
        resolve_rerun_target("head", "ui-contract", FakeCircle(data))
    data = fixtures()
    data["/pipeline/b"]["vcs"] = None
    with pytest.raises(TargetNotFound):
        resolve_rerun_target("head", "ui-contract", FakeCircle(data))
    data = fixtures()
    data["/workflow/c/job"]["items"].append({"id": "e", "name": "ui-contract"})
    with pytest.raises(AmbiguousTarget):
        resolve_rerun_target("head", "ui-contract", FakeCircle(data))


def test_bad_pagination_and_ids_fail_closed():
    data = fixtures()
    data["/project/gh/acme/app/pipeline?page-token=next"]["next_page_token"] = "next"
    with pytest.raises(RerunError):
        resolve_rerun_target("head", "ui-contract", FakeCircle(data))
    with pytest.raises(RerunError):
        rerun_job(FakeCircle({}), "../other", "a")


@pytest.mark.parametrize("status,expected", [("success", "success"), ("failed", "failed"), ("canceled", "failed"), ("running", "timeout")])
def test_wait_terminal_and_timeout(status, expected):
    client = FakeCircle({"/workflow/c/job": {"items": [{"id": "d", "name": "ui-contract", "status": status}]}})
    result = wait_for_job(client, "c", "ui-contract", 0)
    assert result.status == expected
    assert result.url == "https://app.circleci.com/workflow/c/job/d"


def test_wait_polls_and_missing_timeout():
    client = FakeCircle({"/workflow/c/job": [
        {"items": []}, {"items": [{"id": "d", "name": "ui-contract", "status": "success"}]}]})
    assert wait_for_job(client, "c", "ui-contract", 1, poll_interval=0.001).status == "success"
    assert wait_for_job(FakeCircle({"/workflow/c/job": {"items": []}}), "c", "ui-contract", 0).url is None


def test_guard_persists_and_budget_is_shared(tmp_path):
    db = tmp_path / "state.db"
    with Store(db) as store:
        store.migrate()
        guard = RerunGuard(store, 2)
        guard.reserve("p", "head", "digest")
        assert guard.can_rerun()
    with Store(db) as store:
        guard = RerunGuard(store, 2)
        with pytest.raises(GuardRefused, match="Evidence"):
            guard.reserve("p", "head", "digest")
        guard.reserve("other", "head", "digest")
        assert not guard.can_rerun()
        with pytest.raises(GuardRefused, match="limit"):
            guard.reserve("p", "head", "new")


def test_project_job_name_configuration():
    assert job_name_for_project({"ui_contract": '{"job_name":"ui-check"}'}) == "ui-check"
    assert job_name_for_project({"ui_contract": "free-form contract"}, "explicit") == "explicit"
    with pytest.raises(RerunError):
        job_name_for_project({"ui_contract": "free-form contract"})
