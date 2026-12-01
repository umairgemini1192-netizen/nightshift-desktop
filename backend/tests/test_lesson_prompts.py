from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.lesson_prompts import append_lessons, relevance_tags, LESSON_PROMPT_MAX_CHARS
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.events import EventBus
from nightshift.lessons import LessonsLibrary
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store


def add(library, ident, stage, text, **tags):
    library.add(id=ident, kind='lesson', text=text, tags={'stage': [stage], **tags}, replay={'pytest': 'scenario'})


def test_tags_and_best_effort_injection(tmp_path):
    with Store(tmp_path / 'db') as store:
        store.migrate()
        library = LessonsLibrary(store)
        events = EventBus(store)
        assert relevance_tags(stage='ci_fix', project_id='project', paths=['backend/a.PY', 'src/x.ts', 'README'], error_type='ci_test_failure') == {
            'stage': ['ci_fix'], 'project': ['project'], 'language': ['python', 'typescript'],
            'file_area': ['backend', 'src'], 'error_type': ['ci_test_failure']}
        context = lambda: {'project_id': 'project', 'paths': ['backend/a.py']}
        original = 'Original prompt\n'
        assert append_lessons(original, store=store, events=events, phase_id='p', task_id='t', stage='implement', context=context) == original
        add(library, 'active', 'implement', 'Keep the evidence.', language=['python'])
        add(library, 'archived', 'implement', 'Old advice.')
        library.approve_archive(library.request_archive('archived', 'requester'), 'owner')
        add(library, 'oversize', 'implement', 'x' * LESSON_PROMPT_MAX_CHARS)
        result = append_lessons(original, store=store, events=events, phase_id='p', task_id='t', stage='implement', context=context)
        assert result.startswith(original + '\n\nRelevant lessons:\n')
        assert 'Keep the evidence.' in result and 'Old advice.' not in result and 'x' * 100 not in result
        assert len(result) - len(original) - 2 <= LESSON_PROMPT_MAX_CHARS
        event = next(e for e in store.list_events() if e['kind'] == 'lessons.injected')
        assert 'active' in event['plain_text'] and 'archived' not in event['plain_text'] and 't' in event['plain_text']
        with patch.object(LessonsLibrary, 'select_relevant_lessons', side_effect=RuntimeError('failure')):
            assert append_lessons(original, store=store, events=events, phase_id='p', task_id='t', stage='implement', context=context) == original
        assert any(e['kind'] == 'lessons.warning' and e['level'] == 'warn' for e in store.list_events())


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['ci_fix', 'review_fix'])
async def test_fixer_prompt_contains_relevant_lesson(tmp_path, stage):
    with Store(tmp_path / 'db') as store:
        store.migrate()
        store.create_project('project', 'Project', 'owner/repo', str(tmp_path))
        store.create_plan('plan', 'project', 'Plan')
        store.upsert_phase('p1', 'plan', 'Phase', 'feat/p1')
        add(LessonsLibrary(store), 'fix', stage, 'Follow fixer guidance.', project=['project'])
        vcs = FakeGitGh()
        vcs.add_pr('feat/p1', number=103)
        if stage == 'ci_fix':
            vcs.ci_results[103] = [False, False, True]
        seen = []
        def capture(prompt, wd, model, effort):
            seen.append((wd / '.nightshift_prompt.md').read_text(encoding='utf-8'))
        fixer = FakeRunner(name='agy', on_call=capture)
        reviewer = FakeRunner(name='codex', responses=[
            RunnerResult(rc=0, stdout='[P1] Fix the problem', stderr=''),
            RunnerResult(rc=0, stdout='[P2] Minor suggestion', stderr=''),
        ])
        runners = {'agy': fixer, 'codex': reviewer}
        manager = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), runners)
        wt = tmp_path / 'wt'
        wt.mkdir()
        await manager.watch_and_heal(repo='owner/repo', local_repo=tmp_path, worktree_dir=wt,
            phase_id='p1', phase_title='Phase', branch='feat/p1', pr_number=103,
            initial_engine='agy', risk=RiskAssessment(level='critical' if stage == 'review_fix' else 'low'), max_retries=2)
        assert any('Follow fixer guidance.' in prompt for prompt in seen)
        assert any(e['kind'] == 'lessons.injected' and 'fix' in e['plain_text'] for e in store.list_events())

@pytest.mark.asyncio
async def test_implementer_prompt_contains_relevant_lesson(tmp_path):
    from nightshift.engine.logins import LoginHealthChecker
    from nightshift.engine.planner import PhaseDefinition
    from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig

    with Store(tmp_path / 'db') as store:
        store.migrate()
        add(LessonsLibrary(store), 'implement', 'implement', 'Follow implementation guidance.',
            project=['project'], language=['python'], file_area=['backend'])
        vcs = FakeGitGh()
        seen = []
        def capture(prompt, wd, model, effort):
            seen.append((wd / '.nightshift_prompt.md').read_text(encoding='utf-8'))
            vcs.add_pr('feat/p1', number=501)
        runners = {'agy': FakeRunner(name='agy', on_call=capture)}
        quota = QuotaLedger(store)
        login = LoginHealthChecker(store=store, quota_ledger=quota,
            command_runner=lambda cmd, timeout: (0, '{"loggedIn": true}\nLogged in to github.com\nOK', '', False))
        engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners=runners, login_checker=login)
        project = ProjectConfig(id='project', name='Project', repo='owner/repo',
            local_path=tmp_path / 'repo', output_dir=tmp_path / 'out')
        project.local_path.mkdir()
        phase = PhaseDefinition(id='p1', title='Phase', branch='feat/p1', prompt='Implement', allowed_globs=['backend/app.py'])
        with patch('nightshift.engine.state_machine.WORKTREE_ROOT', tmp_path / 'worktrees'), patch('nightshift.engine.logins.resolve_bin', return_value='tool.exe'), patch('nightshift.engine.state_machine.shutil.disk_usage', return_value=(20 * 1024**3, 0, 20 * 1024**3)):
            await engine.execute_plan(project, [phase], plan_id='plan')
        assert any('Follow implementation guidance.' in prompt for prompt in seen)
        assert any(e['kind'] == 'lessons.injected' and 'implement' in e['plain_text'] for e in store.list_events())
