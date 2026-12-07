"""Code health: metrics parsing, hotspot selection, validating the LLM's verdict, the
follow-up job, when it's queued, and the admin-only endpoints."""

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from models import AppConfig, CodeHealthReport
from tests.conftest import FakeArqPool, auth_headers, make_repo, make_submission, make_user
from worker import tasks
from worker.analysis import code_health as ch
from worker.analysis.llm import LlmError, LlmResult

LIZARD_CSV = (
    '120,32,900,4,140,"handle@10-150@{r}/app/views.py","{r}/app/views.py","handle","handle( a, b, c, d )",10,150\n'
    '5,1,20,0,5,"tiny@1-5@{r}/app/util.py","{r}/app/util.py","tiny","tiny( )",1,5\n'
    '50,25,400,1,60,"t@1-60@{r}/tests/test_views.py","{r}/tests/test_views.py","t","t( )",1,60\n'
)
VULTURE_OUT = (
    "{r}/app/util.py:20: unused function 'old_helper' (60% confidence, 6 lines)\n"
    "{r}/app/models.py:4: unused variable 'name' (60% confidence)\n"
    "{r}/app/util.py:2: unused import 'os' (90% confidence)\n"
)
JSCPD_REPORT = {
    "statistics": {"total": {"percentage": 6.5, "duplicatedLines": 40}},
    "duplicates": [{"lines": 20, "firstFile": {"name": "app/views.py", "start": 30, "end": 49},
                    "secondFile": {"name": "app/util.py", "start": 8, "end": 27}}],
}


def _repo(tmp_path) -> Path:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "views.py").write_text("\n".join(f"line {i}" for i in range(1, 161)))
    (tmp_path / "app" / "util.py").write_text("\n".join(f"u {i}" for i in range(1, 31)))
    return tmp_path


def _fake_tools(monkeypatch, repo: Path, missing=()):
    calls = []

    async def fake(cmd, cwd=None, timeout=0, env=None):
        calls.append((cmd, cwd))
        tool = cmd[0]
        if tool in missing:
            return 127, "", f"{tool}: command not found"
        if tool == "lizard":
            return 0, LIZARD_CSV.format(r=repo), ""
        if tool == "vulture":
            return 3, VULTURE_OUT.format(r=repo), ""
        out = Path(cmd[cmd.index("--output") + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / "jscpd-report.json").write_text(json.dumps(JSCPD_REPORT))
        return 0, "", ""

    monkeypatch.setattr(ch, "_run", fake)
    return calls


async def test_measure_reads_all_three_tools_and_drops_tests_and_noise(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _fake_tools(monkeypatch, repo)
    m, hotspots = await ch.measure(str(repo))

    assert m["functions"] == 2                                  # the test file's function is left out
    assert m["complex_functions"] == 1 and m["long_functions"] == 1
    assert m["worst_functions"][0] == {"file": "app/views.py", "name": "handle", "start": 10, "end": 150,
                                       "ccn": 32, "nloc": 120, "params": 4}
    assert m["duplication"]["percentage"] == 6.5 and m["duplication"]["clones"] == 1
    # The 60% unused variable (usually a model field) is dropped; the function and the 90% import stay.
    assert [u["message"] for u in m["unused"]["top"]] == ["unused function 'old_helper'", "unused import 'os'"]
    assert m["tools"] == {"lizard": "ok", "jscpd": "ok", "vulture": "ok"}
    assert [h["file"] for h in hotspots] == ["app/views.py", "app/util.py"]
    assert any("complexity 32" in r for r in hotspots[0]["reasons"])
    assert any("duplicate app/util.py:8-27" in r for r in hotspots[0]["reasons"])


async def test_each_tool_gets_a_custos_owned_config_not_the_repos(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".jscpd.json").write_text('{"ignore": ["**/*.py"]}')
    (repo / "pyproject.toml").write_text('[tool.vulture]\nexclude = ["app"]\n')
    (repo / "whitelizard.txt").write_text("handle\n")
    calls = _fake_tools(monkeypatch, repo)
    await ch.measure(str(repo))
    by_tool = {cmd[0]: (cmd, cwd) for cmd, cwd in calls}

    lizard, lizard_cwd = by_tool["lizard"]
    assert not lizard[lizard.index("-W") + 1].startswith(str(repo)) and lizard_cwd != str(repo)
    vulture, vulture_cwd = by_tool["vulture"]
    assert not vulture[vulture.index("--config") + 1].startswith(str(repo)) and vulture_cwd != str(repo)
    assert "@*.get" in vulture[vulture.index("--ignore-decorators") + 1]   # framework-called routes
    jscpd, _ = by_tool["jscpd"]
    assert not jscpd[jscpd.index("--config") + 1].startswith(str(repo))


async def test_a_missing_tool_is_noted_not_fatal(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _fake_tools(monkeypatch, repo, missing=("jscpd", "vulture"))
    m, hotspots = await ch.measure(str(repo))
    assert m["tools"] == {"lizard": "ok", "jscpd": "missing", "vulture": "missing"}
    assert m["functions"] == 2 and hotspots


@pytest.mark.parametrize("rel, skipped", [
    ("app/views.py", False), (".github/scripts.py", False), ("tests/test_x.py", True),
    ("web/app.test.ts", True), ("alembic/versions/0001_init.py", True), ("app/migrations/0002.py", True),
    (".venv-tools/lib/x.py", True), ("static/app.min.js", True), ("node_modules/x/index.js", True),
])
def test_skipped_paths(rel, skipped):
    assert ch._skipped(rel) is skipped


def test_metric_grade_thresholds():
    base = {"functions": 100, "complex_functions": 0, "duplication": {"percentage": 0}, "unused": {"count": 0}}
    assert ch.metric_grade(base) == "lean"
    assert ch.metric_grade({**base, "duplication": {"percentage": 5}}) == "some_bloat"
    assert ch.metric_grade({**base, "complex_functions": 9}) == "overbuilt"
    assert ch.metric_grade({"functions": 0}) == "lean"


def test_excerpt_keeps_real_line_numbers_when_the_file_is_too_big():
    lines = [f"x = {i}" for i in range(1, 2001)]
    out = ch._excerpt(lines, [(1000, 1002)], cap=400)
    assert out.splitlines()[0].strip().startswith("995|")      # 5 lines of context before
    assert "1002| x = 1002" in out and "1| x = 1" not in out.splitlines()[0]
    assert ch._excerpt(["a", "b"], [(1, 1)], cap=400) == "1| a\n2| b"


def test_prompt_only_lists_files_it_actually_included():
    hs = [{"file": f"f{i}.py", "reasons": ["r"], "ranges": [(1, 1)], "lines": ["y"] * 500} for i in range(3)]
    metrics = {"functions": 1, "files": 1, "nloc": 1, "avg_ccn": 1, "complex_functions": 0, "long_functions": 0,
               "duplication": {"percentage": 0, "duplicated_lines": 0, "clones": 0}, "unused": {"count": 0}}
    text, shown = ch.prompt(metrics, hs, max_chars=5000)
    assert list(shown) == ["f0.py"] and "=== f1.py ===" not in text


def test_validate_keeps_only_grounded_items():
    shown = {"app/views.py": 160}
    raw = {"grade": "overbuilt", "summary": "  Too   many layers.  ", "items": [
        {"file": "./app/views.py", "line_start": 10, "line_end": 999, "category": "over_abstraction",
         "title": "Factory with one product", "problem": "`MakerFactory` builds one thing.",
         "simpler": "Call `Maker()` directly.", "effort": "small"},
        {"file": "app/elsewhere.py", "line_start": 1, "line_end": 2, "category": "dead_code",
         "title": "Not shown", "problem": "x", "simpler": "y", "effort": "small"},
        {"file": "app/views.py", "line_start": 500, "line_end": 501, "category": "dead_code",
         "title": "Past the end", "problem": "x", "simpler": "y", "effort": "small"},
        {"file": "app/views.py", "line_start": 20, "line_end": 25, "category": "made_up",
         "title": "Odd category", "problem": "p", "simpler": "s", "effort": "huge"},
    ]}
    grade, summary, items, dropped = ch.validate(raw, shown, {"functions": 0})
    assert grade == "overbuilt" and summary == "Too many layers." and dropped == 2
    assert [(i["ref"], i["line_start"], i["line_end"]) for i in items] == [("H-01", 10, 160), ("H-02", 20, 25)]
    assert items[1]["category"] == "other" and items[1]["effort"] == "medium"


def test_validate_keeps_only_the_first_few_split_suggestions():
    shown = {"a.py": 100}
    raw = {"grade": "some_bloat", "items": [
        {"file": "a.py", "line_start": n, "line_end": n, "category": c, "title": f"t{n}", "problem": "p",
         "simpler": "s", "effort": "small"}
        for n, c in ((1, "overlong_function"), (2, "overlong_function"), (3, "overlong_function"), (4, "dead_code"))]}
    _, _, items, dropped = ch.validate(raw, shown, {})
    assert [i["title"] for i in items] == ["t1", "t2", "t4"] and dropped == 1
    assert [i["ref"] for i in items] == ["H-01", "H-02", "H-03"]


def test_validate_falls_back_to_the_metric_grade():
    metrics = {"functions": 100, "complex_functions": 20, "duplication": {"percentage": 0}, "unused": {"count": 0}}
    grade, _, items, _ = ch.validate({"grade": "terrible"}, {}, metrics)
    assert grade == "overbuilt" and items == []


@pytest.mark.skipif(not all(shutil.which(t) for t in ("lizard", "jscpd", "vulture")),
                    reason="lizard, jscpd and vulture aren't installed here")
async def test_real_tools_on_a_tiny_repo(tmp_path):
    repo = tmp_path / "r"
    (repo / "app").mkdir(parents=True)
    branchy = "def tangled(x):\n" + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(20)) + "    return -1\n"
    block = "".join(f"    total = total + values[{i}] * {i}\n" for i in range(12))
    (repo / "app" / "a.py").write_text(branchy + "\n\ndef copy_one(values):\n    total = 0\n" + block + "    return total\n")
    (repo / "app" / "b.py").write_text("def copy_two(values):\n    total = 0\n" + block + "    return total\n\n\n"
                                       "def never_called():\n    return 1\n")
    m, hotspots = await ch.measure(str(repo))
    assert m["tools"] == {"lizard": "ok", "jscpd": "ok", "vulture": "ok"}
    assert m["worst_functions"][0]["name"] == "tangled" and m["worst_functions"][0]["ccn"] >= 20
    assert m["duplication"]["clones"] >= 1
    assert any("never_called" in u["message"] for u in m["unused"]["top"])
    assert hotspots[0]["file"] == "app/a.py"


# ── the job ───────────────────────────────────────────────────────────────────

METRICS = {"functions": 10, "files": 2, "nloc": 100, "avg_ccn": 4, "complex_functions": 1, "long_functions": 0,
           "duplication": {"percentage": 0, "duplicated_lines": 0, "clones": 0, "top": []},
           "unused": {"count": 0, "top": []}}


def _patch_job(monkeypatch, tmp_path, hotspots, llm=None):
    async def fake_clone(url, sha, base_dir, github_token=""):
        d = tmp_path / "clone"
        d.mkdir(exist_ok=True)
        return str(d)

    async def fake_measure(repo_path):
        return dict(METRICS), hotspots

    async def fake_complete(client, provider, user_prompt, spec):
        assert spec is ch.SPEC
        if isinstance(llm, Exception):
            raise llm
        return LlmResult(value=llm, prompt_tokens=1200, completion_tokens=300)

    monkeypatch.setattr(tasks, "clone_repo", fake_clone)
    monkeypatch.setattr(tasks.code_health, "measure", fake_measure)
    monkeypatch.setattr(tasks, "complete", fake_complete)


HOT = [{"file": "app/views.py", "score": 9, "reasons": ["r"], "ranges": [(1, 5)], "lines": ["x"] * 40}]


async def _report(db, sub):
    return (await db.execute(select(CodeHealthReport).where(CodeHealthReport.submission_id == sub.id)
                             .execution_options(populate_existing=True))).scalar_one()


async def test_job_saves_the_verdict_and_cleans_up(db, monkeypatch, tmp_path):
    await make_repo(db, "org/r", owner="x")
    sub = await make_submission(db, "org/r")
    _patch_job(monkeypatch, tmp_path, HOT, llm={"grade": "some_bloat", "summary": "One wrapper too many.", "items": [
        {"file": "app/views.py", "line_start": 2, "line_end": 4, "category": "over_abstraction", "title": "Wrapper",
         "problem": "`Svc` only forwards.", "simpler": "Call the function.", "effort": "small"}]})

    await tasks.run_code_health({}, str(sub.id))

    r = await _report(db, sub)
    assert (r.status, r.grade, r.summary, r.error) == ("complete", "some_bloat", "One wrapper too many.", None)
    assert [i["ref"] for i in r.items] == ["H-01"] and r.metrics["functions"] == 10
    assert (r.prompt_tokens, r.completion_tokens) == (1200, 300) and r.requested_by == "auto"
    assert not (tmp_path / "clone").exists()


async def test_job_without_hotspots_skips_the_llm(db, monkeypatch, tmp_path):
    await make_repo(db, "org/r", owner="x")
    sub = await make_submission(db, "org/r")
    _patch_job(monkeypatch, tmp_path, [], llm=AssertionError("the LLM must not be called"))
    await tasks.run_code_health({}, str(sub.id))
    r = await _report(db, sub)
    assert (r.status, r.items, r.model) == ("complete", [], None) and "Nothing stood out" in r.summary


async def test_job_keeps_the_metrics_when_the_llm_fails(db, monkeypatch, tmp_path):
    await make_repo(db, "org/r", owner="x")
    sub = await make_submission(db, "org/r")
    _patch_job(monkeypatch, tmp_path, HOT, llm=LlmError("model unreachable"))
    await tasks.run_code_health({}, str(sub.id))
    r = await _report(db, sub)
    assert r.status == "complete" and r.grade == ch.metric_grade(METRICS) and r.metrics
    assert "model unreachable" in r.error and "metrics alone" in r.error


async def test_job_failure_is_recorded(db, monkeypatch, tmp_path):
    await make_repo(db, "org/r", owner="x", token="ghp_" + "z" * 36)
    sub = await make_submission(db, "org/r")
    _patch_job(monkeypatch, tmp_path, HOT)

    async def broken_clone(url, sha, base_dir, github_token=""):
        raise RuntimeError(f"clone failed for https://{github_token}@github.com/org/r")

    monkeypatch.setattr(tasks, "clone_repo", broken_clone)
    await tasks.run_code_health({}, str(sub.id))
    r = await _report(db, sub)
    assert r.status == "failed" and "clone failed" in r.error and "ghp_" not in r.error


async def test_job_for_a_missing_submission_is_a_noop():
    await tasks.run_code_health({}, "00000000-0000-0000-0000-000000000000")


async def test_scan_queues_code_health_only_when_on_and_not_a_pr(db, monkeypatch, tmp_path):
    await make_repo(db, "org/r", owner="x")

    async def fake_clone(url, sha, base_dir, github_token=""):
        return str(tmp_path)

    async def fake_sast(path, extra=()):
        return []

    async def no_check(**kw):
        return None

    monkeypatch.setattr(tasks, "clone_repo", fake_clone)
    monkeypatch.setattr(tasks, "_run_sast", fake_sast)
    monkeypatch.setattr(tasks, "post_github_check", no_check)

    async def scan(pr_number=None):
        sub = await make_submission(db, "org/r", status="pending")
        sub.pr_number = pr_number
        await db.commit()
        pool = FakeArqPool()
        await tasks.analyze_submission({"redis": pool}, str(sub.id))
        return [name for name, _ in pool.jobs]

    assert await scan() == []                                  # off by default
    db.add(AppConfig(key="code_health_enabled", value="True", updated_by="t"))
    await db.commit()
    assert await scan() == ["run_code_health"]
    assert await scan(pr_number=7) == []                       # default-branch scans only


# ── endpoints ─────────────────────────────────────────────────────────────────

async def test_endpoints_are_admin_only(client, db):
    await make_user(db, "ana")
    await make_repo(db, "org/r", owner="ana")
    sub = await make_submission(db, "org/r")
    assert (await client.get(f"/submissions/{sub.id}/code-health", headers=auth_headers("ana"))).status_code == 403
    assert (await client.post(f"/submissions/{sub.id}/code-health", headers=auth_headers("ana"))).status_code == 403


async def test_admin_can_run_and_read_a_report(client, db):
    await make_user(db, "root", role="admin")
    await make_repo(db, "org/r", owner="root")
    sub = await make_submission(db, "org/r")
    sub.pr_number = 4                                           # on demand works for PR runs too
    await db.commit()
    h = auth_headers("root")

    before = (await client.get(f"/submissions/{sub.id}/code-health", headers=h)).json()
    assert before == {"enabled": False, "is_pr": True, "status": "none"}

    resp = await client.post(f"/submissions/{sub.id}/code-health", headers=h)
    assert resp.status_code == 202 and resp.json()["status"] == "queued"
    assert resp.json()["requested_by"] == "root"
    from main import app
    assert app.state.arq_pool.jobs == [("run_code_health", (str(sub.id),))]

    again = await client.post(f"/submissions/{sub.id}/code-health", headers=h)
    assert again.status_code == 409                              # already in progress


async def test_a_stale_queued_report_can_be_replaced(client, db):
    await make_user(db, "root", role="admin")
    await make_repo(db, "org/r", owner="root")
    sub = await make_submission(db, "org/r")
    db.add(CodeHealthReport(submission_id=sub.id, status="running",
                            created_at=datetime.now(UTC) - timedelta(hours=3)))
    await db.commit()
    resp = await client.post(f"/submissions/{sub.id}/code-health", headers=auth_headers("root"))
    assert resp.status_code == 202
    rows = (await db.execute(select(CodeHealthReport))).scalars().all()
    assert len(rows) == 1


async def test_run_404s_if_the_repo_is_no_longer_tracked(client, db):
    await make_user(db, "root", role="admin")
    repo = await make_repo(db, "org/r", owner="root")
    sub = await make_submission(db, "org/r")
    await db.delete(repo)
    await db.commit()
    assert (await client.post(f"/submissions/{sub.id}/code-health", headers=auth_headers("root"))).status_code == 404
