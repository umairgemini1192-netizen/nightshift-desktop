import pytest

from nightshift.engine.ci_rerun import (
    AmbiguousTarget, CircleClient, GuardRefused, RerunError, RerunGuard, TargetNotFound,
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
    data["/project/gh/acme/app/pipeline?page-token=next"]["items"] = []
    data["/project/gh/acme/app/pipeline?page-token=next"]["next_page_token"] = "next"
    with pytest.raises(RerunError):
        resolve_rerun_target("head", "ui-contract", FakeCircle(data))
    with pytest.raises(RerunError):
        rerun_job(FakeCircle({}), "../other", "a")


@pytest.mark.parametrize("status,expected", [("success", "success"), ("failed", "failed"), ("canceled", "failed"), ("timedout", "failed"), ("infrastructure_fail", "failed"), ("terminated-unknown", "failed"), ("running", "timeout")])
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


def test_job_names_are_stripped():
    assert job_name_for_project({"ui_contract": {"job_name": "  ui-check  "}}) == "ui-check"
    assert job_name_for_project({}, "  explicit  ") == "explicit"


def test_pipeline_scan_is_bounded_and_stops_at_first_match():
    data = fixtures()
    data["/project/gh/acme/app/pipeline?page-token=next"]["next_page_token"] = "unused"
    assert resolve_rerun_target("head", "ui-contract", FakeCircle(data)) == ("c", "d")
    class Endless:
        project_slug = "gh/acme/app"
        def __init__(self):
            self.calls = 0
        def get(self, path):
            self.calls += 1
            return {"items": [{"vcs": {"revision": "old"}}], "next_page_token": str(self.calls)}
    client = Endless()
    with pytest.raises(TargetNotFound):
        resolve_rerun_target("head", "ui-contract", client)
    assert client.calls == 10


def test_circle_client_uses_safe_opener_and_headers(monkeypatch):
    import nightshift.engine.ci_rerun as rerun
    import nightshift.engine.vcs as vcs
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"ok": true}'
    class Opener:
        def __init__(self): self.requests = []
        def open(self, req, timeout):
            self.requests.append((req, timeout))
            return Response()
    opener = Opener()
    monkeypatch.setattr(vcs, "_SAFE_CIRCLE_OPENER", opener)
    monkeypatch.setattr(rerun, "_SAFE_CIRCLE_OPENER", opener)
    client = CircleClient("gh/a/b", "secret")
    assert client.get("/test") == {"ok": True}
    assert client.post("/test", {"x": 1}) == {"ok": True}
    get, post = [request for request, timeout in opener.requests]
    assert get.get_method() == "GET" and get.get_header("Circle-token") == "secret"
    assert post.get_method() == "POST" and post.get_header("Circle-token") == "secret"
    assert post.get_header("Content-type") == "application/json"
    assert post.data == b'{"x": 1}'
    assert CircleClient("gh/a/b").headers == {}


def test_ui_contract_rerun_is_once_per_manifest_and_records_failures(tmp_path, monkeypatch):
    import nightshift.engine.ci_rerun as rerun
    client = FakeCircle(fixtures())
    monkeypatch.setattr(rerun, "CircleClient", lambda *args: client)
    monkeypatch.setattr(rerun, "wait_for_job", lambda *args, **kwargs: rerun.JobResult("success", "https://circleci.com/job"))
    project = {"id": "p", "repo": "acme/app", "ui_contract": {"job_name": "ui-contract"}}
    with Store(tmp_path / "state.db") as store:
        store.migrate()
        rows = []
        monkeypatch.setattr(store, "record_guard_result", lambda phase, guard, *, passed, detail: rows.append((passed, detail)))
        rerun.rerun_ui_contract(store, project, "phase", "head", b"manifest")
        rerun.rerun_ui_contract(store, project, "phase", "head", b"manifest")
        rerun.rerun_ui_contract(store, {**project, "ui_contract": ""}, "phase", "head", b"other")
        assert len(client.posts) == 1
        assert len(rows) == 2
        assert rows[0][0] == 1 and "https://circleci.com/job" in rows[0][1]
        assert rows[1][0] == 0 and "Evidence already" in rows[1][1]


def test_ui_contract_rerun_swallows_failure(tmp_path, monkeypatch):
    import nightshift.engine.ci_rerun as rerun
    def fail(*args):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(rerun, "CircleClient", fail)
    with Store(tmp_path / "state.db") as store:
        store.migrate()
        rows = []
        monkeypatch.setattr(store, "record_guard_result", lambda phase, guard, *, passed, detail: rows.append((passed, detail)))
        rerun.rerun_ui_contract(store, {"id": "p", "repo": "a/b", "ui_contract": {"job_name": "ui"}}, "phase", "head", b"manifest")
        row = rows[0]
        assert row[0] == 0 and "unavailable" in row[1]


def test_pipeline_count_cap():
    class LargePage:
        project_slug = "gh/acme/app"
        def get(self, path):
            return {"items": [{"vcs": {"revision": "old"}}] * 500 +
                    [{"id": "a", "vcs": {"revision": "head"}}]}
    with pytest.raises(TargetNotFound):
        resolve_rerun_target("head", "ui-contract", LargePage())


@pytest.mark.parametrize("result", ["failed", "timeout"])
def test_ui_contract_rerun_records_nonpassing_results(tmp_path, monkeypatch, result):
    import nightshift.engine.ci_rerun as rerun
    client = FakeCircle(fixtures())
    monkeypatch.setattr(rerun, "CircleClient", lambda *args: client)
    monkeypatch.setattr(rerun, "wait_for_job", lambda *args, **kwargs: rerun.JobResult(result, None))
    with Store(tmp_path / "state.db") as store:
        store.migrate()
        rows = []
        monkeypatch.setattr(store, "record_guard_result", lambda phase, guard, *, passed, detail: rows.append((passed, detail)))
        rerun.rerun_ui_contract(store, {"id": "p", "repo": "a/b", "ui_contract": {"job_name": "ui-contract"}}, "phase", "head", b"manifest")
        assert rows == [(False, f"UI contract job {result}")]


def test_stale_candidate_pipeline_does_not_hide_authoritative_one():
    data = fixtures()
    data["/project/gh/acme/app/pipeline?page-token=next"]["items"] = [
        {"id": "e", "vcs": {"revision": "head"}},
        {"id": "b", "vcs": {"revision": "head"}},
    ]
    data["/pipeline/e"] = {"id": "e", "vcs": {"revision": "other"}}
    assert resolve_rerun_target("head", "ui-contract", FakeCircle(data)) == ("c", "d")

