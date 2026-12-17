from types import SimpleNamespace

import pytest

from latest_ai_development import scoring
from latest_ai_development.analyzers import ci, coverage, diff, duplication, filters, linters, patterns, risk, secrets
from latest_ai_development.config import ReviewConfig
from latest_ai_development.github.mcp_client import parse_result
from latest_ai_development.github.pr_ref import PRRefError, parse_pr_ref
from latest_ai_development.schemas import FileChange, Finding

PATCH = """@@ -10,4 +10,5 @@ def f():
     a = 1
-    b = 2
+    b = 3
+    c = 4
     return a
\\ No newline at end of file
@@ -40,2 +41,2 @@
-x = 1
+x  =  1
"""


# ---------- PR refs ----------
@pytest.mark.parametrize("text,expected", [
    ("https://github.com/acme/svc/pull/12", ("acme", "svc", 12)),
    ("please review https://github.com/a-b/c.d/pull/3/files", ("a-b", "c.d", 3)),
    ("acme/svc#9", ("acme", "svc", 9)),
    ("review acme/svc#9, thanks", ("acme", "svc", 9)),
])
def test_parse_pr_ref(text, expected):
    r = parse_pr_ref(text)
    assert (r.owner, r.repo, r.number) == expected


def test_parse_pr_ref_number_needs_default_repo():
    assert parse_pr_ref("#5", "acme/svc").number == 5
    with pytest.raises(PRRefError):
        parse_pr_ref("5")
    with pytest.raises(PRRefError):
        parse_pr_ref("no ref here", "acme/svc")


# ---------- diff ----------
def test_parse_patch_line_numbers():
    hunks = diff.parse_patch(PATCH)
    assert len(hunks) == 2
    assert diff.added_lines(hunks) == [11, 12, 41]
    assert diff.commentable_lines(hunks) == {10, 11, 12, 13, 41}
    assert diff.added_text(hunks)[0] == (11, "    b = 3")


def test_whitespace_only_detection():
    hunks = diff.parse_patch("@@ -1,1 +1,1 @@\n-x = 1\n+x  =  1")
    assert diff.is_whitespace_only(hunks)
    assert not diff.is_whitespace_only(diff.parse_patch(PATCH))


def test_compact_trims_context():
    body = "\n".join([f" ctx{i}" for i in range(20)] + ["+new"] + [f" tail{i}" for i in range(20)])
    out = diff.compact("f.py", diff.parse_patch("@@ -1,40 +1,41 @@\n" + body), context=2)
    assert "+ new" in out and "ctx18" in out and "ctx0" not in out and "tail5" not in out


# ---------- filters ----------
def test_ignore_globs_match_root_and_nested():
    g = ReviewConfig().all_ignore_globs
    assert filters.matches("package-lock.json", g)
    assert filters.matches("web/package-lock.json", g)
    assert filters.matches("dist/app.js", g)
    assert not filters.matches("src/app.py", g)


@pytest.mark.parametrize("path,is_test", [
    ("tests/test_db.py", True), ("src/db_test.go", True), ("web/a.spec.ts", True),
    ("src/__tests__/x.js", True), ("src/contest.py", False), ("src/latest.py", False),
])
def test_is_test_file(path, is_test):
    assert filters.is_test_file(path) is is_test


# ---------- secrets ----------
def test_secret_provider_pattern_is_critical_and_masked():
    key = "AKIAIOSFODNN7EXAMPLQ"
    [f] = secrets.scan("app/x.py", [(3, f'KEY = "{key}"')])
    assert f.sev == "Critical" and f.rule == "secret/aws-access-key"
    assert key not in f.evidence and "AKIA" in f.evidence


def test_secret_generic_entropy_and_placeholders():
    assert secrets.scan("a.py", [(1, 'password = "Zx9!qL2#vR7$mT4"')])[0].rule == "secret/generic"
    for safe in ['password = "changeme123"', 'api_key = "${API_KEY}"', 'token = "<your-token>"',
                 'password = "aaaaaaaaaaaa"', 'password = os.environ["PW"]']:
        assert secrets.scan("a.py", [(1, safe)]) == [], safe


def test_secret_in_test_file_is_downgraded():
    [f] = secrets.scan("tests/test_x.py", [(1, 'token = "ghp_' + "A" * 36 + '"')])
    assert f.sev == "High"


# ---------- patterns ----------
@pytest.mark.parametrize("lang,line,rule", [
    ("python", 'cur.execute(f"SELECT * FROM t WHERE id = {uid}")', "pattern/sql-fstring"),
    ("python", 'cur.execute("SELECT * FROM t WHERE id = %s" % uid)', "pattern/sql-format"),
    ("javascript", "db.query(`SELECT * FROM t WHERE id = ${id}`)", "pattern/sql-template"),
    ("python", "subprocess.run(cmd, shell=True)", "pattern/shell-true"),
    ("python", "requests.get(url, verify=False)", "pattern/verify-false"),
    ("python", "data = yaml.load(fh)", "pattern/yaml-unsafe"),
    ("python", "    except:", "pattern/bare-except"),
    ("javascript", "el.innerHTML = userInput", "pattern/inner-html"),
    ("python", "result = eval(expr)", "pattern/eval"),
])
def test_patterns_detect(lang, line, rule):
    assert rule in {f.rule for f in patterns.scan("f", lang, [(1, line)])}


@pytest.mark.parametrize("lang,line", [
    ("python", "cur.execute('SELECT * FROM t WHERE id = %s', (uid,))"),
    ("python", "data = yaml.load(fh, Loader=yaml.SafeLoader)"),
    ("python", "# result = eval(expr)"),
    ("python", "model.evaluate(x)"),
    ("python", "except ValueError:"),
    ("javascript", "el.textContent = userInput"),
])
def test_patterns_no_false_positive(lang, line):
    assert patterns.scan("f", lang, [(1, line)]) == []


def test_pattern_language_scoping():
    assert patterns.scan("f.go", "go", [(1, "subprocess.run(cmd, shell=True)")]) == []


# ---------- risk ----------
def test_risk_tags():
    assert {"auth", "api"} <= set(risk.tag("src/auth/routes.py", []))
    assert "data" in risk.tag("src/x.py", ["cursor.execute(q)"])
    assert risk.tag("src/util/strings.py", ["return s.strip()"]) == []


# ---------- duplication ----------
BLOCK = [f"    value_{i} = compute(item, {i})" for i in range(8)]


def test_duplicate_against_existing_file():
    added = {"app/new.py": [(10 + i, t) for i, t in enumerate(BLOCK)]}
    existing = {"app/old.py": "def f(item):\n" + "\n".join(BLOCK) + "\n"}
    [f] = duplication.find_duplicates(added, existing)
    assert f.path == "app/new.py" and f.line == 10 and f.end_line == 17
    assert "already exists at app/old.py:2-9" in f.title


def test_duplicate_within_pr_reported_once():
    added = {"a.py": [(1 + i, t) for i, t in enumerate(BLOCK)],
             "b.py": [(50 + i, t) for i, t in enumerate(BLOCK)]}
    found = duplication.find_duplicates(added)
    assert len(found) == 1 and "also added in this PR" in found[0].title


def test_added_code_not_duplicate_of_itself():
    added = {"a.py": [(1 + i, t) for i, t in enumerate(BLOCK)]}
    assert duplication.find_duplicates(added, {"a.py": "\n".join(BLOCK)}) == []


def test_trivial_lines_ignored():
    added = {"a.py": [(i, "}") for i in range(20)], "b.py": [(i, "}") for i in range(20)]}
    assert duplication.find_duplicates(added) == []


# ---------- linters ----------
def test_ruff_only_reports_added_lines():
    src = "import os\nimport json\n\n\nprint(undefined_name)\n"
    found = linters.lint("m.py", "python", src, added={2, 5})
    rules = {(f.rule, f.line) for f in found}
    assert ("ruff/F401", 2) in rules            # json unused, on an added line
    assert ("ruff/F401", 1) not in rules         # os unused but pre-existing line
    assert any(f.rule == "ruff/F821" and f.sev == "High" for f in found)


def test_lint_unknown_language_noop():
    assert linters.lint("a.rs", "rust", "fn main(){}", {1}) == []


# ---------- coverage ----------
LCOV = "SF:/runner/work/r/r/src/app.py\nDA:1,1\nDA:2,0\nDA:3,0\nDA:5,4\nend_of_record\n"
COBERTURA = """<?xml version="1.0"?><coverage><sources><source>/w/repo</source></sources>
<packages><package><classes><class filename="src/app.py"><lines>
<line number="1" hits="1"/><line number="2" hits="0"/><line number="3" hits="2"/>
</lines></class></classes></package></packages></coverage>"""
ISTANBUL = ('{"/w/web/src/a.js": {"path": "/w/web/src/a.js", "statementMap": {"0": {"start": {"line": 1}, '
            '"end": {"line": 2}}, "1": {"start": {"line": 4}, "end": {"line": 4}}}, "s": {"0": 3, "1": 0}}}')


def test_parse_formats():
    assert coverage.parse_any("lcov.info", LCOV.encode())["/runner/work/r/r/src/app.py"] == {1: 1, 2: 0, 3: 0, 5: 4}
    assert coverage.parse_any("coverage.xml", COBERTURA.encode())["/w/repo/src/app.py"] == {1: 1, 2: 0, 3: 2}
    assert coverage.parse_any("coverage-final.json", ISTANBUL.encode())["/w/web/src/a.js"] == {1: 3, 2: 3, 4: 0}


def test_diff_coverage_counts_only_executable_changed_lines():
    reports = {"lcov": coverage.parse_lcov(LCOV)}
    res = coverage.diff_coverage(reports, {"src/app.py": [2, 3, 4, 5], "src/other.py": [1]})
    assert (res.changed_lines, res.covered_lines) == (3, 1)      # line 4 not executable
    assert res.uncovered == {"src/app.py": [(2, 3)]}
    assert res.percent == 33.3
    assert "src/other.py" in res.note


def test_resolve_ambiguous_basename_rejected():
    assert coverage.resolve("/x/a/util.py", {"a/util.py", "b/util.py"}) == "a/util.py"
    assert coverage.resolve("/x/util.py", {"a/util.py", "b/util.py"}) is None


def test_coverage_file_detection():
    assert coverage.is_coverage_file("reports/lcov.info")
    assert coverage.is_coverage_file("cobertura-coverage.xml")
    assert not coverage.is_coverage_file("index.html")


# ---------- CI + test heuristics ----------
def test_summarise_checks_ignores_self_and_detects_states():
    own = {"name": "ai-review", "status": "in_progress"}
    assert ci.summarise_checks([own]).status == "unavailable"
    assert ci.summarise_checks([own, {"name": "t", "status": "completed", "conclusion": "success"}]).status == "passed"
    assert ci.summarise_checks([{"name": "t", "status": "completed", "conclusion": "failure"}]).status == "failed"
    assert ci.summarise_checks([{"name": "t", "status": "queued"}]).status == "pending"


def test_own_running_job_is_not_ci(monkeypatch):
    """Seen in Actions: our job 'review' was in_progress, so the agent waited 10 min for itself."""
    monkeypatch.setenv("GITHUB_RUN_ID", "49973326227")
    monkeypatch.setenv("GITHUB_JOB", "review")
    own_by_url = {"name": "anything", "status": "in_progress",
                  "details_url": "https://github.com/o/r/actions/runs/49973326227/job/1"}
    own_by_name = {"name": "review", "status": "in_progress", "details_url": ""}
    other = {"name": "build", "status": "completed", "conclusion": "success",
             "details_url": "https://github.com/o/r/actions/runs/111/job/2"}
    assert ci.summarise_checks([own_by_url, own_by_name]).status == "unavailable"
    assert ci.summarise_checks([own_by_url, other]).status == "passed"


def test_test_heuristics():
    src = FileChange(path="src/a.py", status="modified", additions=30, language="python")
    t = FileChange(path="tests/test_a.py", status="modified", additions=3, language="python")
    found = ci.test_heuristics([src, t], {"tests/test_a.py": [(4, "it.only('x', () => {})")]})
    assert {f.rule for f in found} == {"tests/skip-or-only"}
    assert found[0].sev == "High"
    assert ci.test_heuristics([src], {})[0].rule == "tests/none-changed"


# ---------- scoring / consolidation ----------
def _f(**kw):
    base = dict(cat="security", sev="High", rule="r", path="a.py", line=1, title="t", evidence="e")
    return Finding(**{**base, **kw})


def test_consolidate_dedupes_moves_offdiff_and_caps_lows():
    fs = [_f(sev="High", conf=0.6), _f(sev="Critical", conf=0.9),          # same spot -> keep Critical
          _f(line=99, rule="r2", evidence="off"),                           # outside diff -> file-level
          *[_f(sev="Low", cat="style", rule="lint", line=i, evidence=str(i)) for i in range(2, 10)]]
    kept, suppressed = scoring.consolidate(fs, {"a.py": set(range(1, 20))})
    assert kept[0].sev == "Critical" and kept[0].id == "F1"
    assert any(f.line is None and f.rule == "r2" for f in kept)
    assert sum(f.rule == "lint" for f in kept) == scoring.MAX_LOW_PER_RULE
    assert len(suppressed) == 8 - scoring.MAX_LOW_PER_RULE    # dedup losers are merged, not "suppressed"


def test_cross_category_llm_duplicates_absorbed():
    """Seen live: one bare `except:` reported 4x across categories by different reviewers."""
    code = _f(cat="correctness", sev="Medium", rule="pattern/bare-except", line=26, evidence="except:")
    llm = [_f(cat="test_ci", sev="Medium", src="llm", rule="llm/test_gap", line=26, evidence="a"),
           _f(cat="maintainability", sev="Low", src="llm", rule="llm/maintainability", line=26, evidence="b"),
           _f(cat="test_ci", sev="Low", src="llm", rule="llm/test_gap", line=27, evidence="c"),
           _f(cat="correctness", sev="High", src="llm", rule="llm/correctness", line=27, evidence="d"),   # stronger: kept
           _f(cat="maintainability", sev="Low", src="llm", rule="llm/maintainability", line=40, evidence="e")]
    cov = _f(cat="test_ci", sev="High", rule="coverage/uncovered", line=26, evidence="span")
    kept, _ = scoring.consolidate([code, cov, *llm], {"a.py": set(range(1, 50))})
    got = {(f.rule, f.line) for f in kept}
    assert got == {("pattern/bare-except", 26), ("coverage/uncovered", 26), ("llm/correctness", 27),
                   ("llm/maintainability", 40)}


def test_llm_duplication_claim_absorbed_by_scanner_dup_block():
    dup = _f(cat="duplication", sev="Low", rule="dup/block", line=13, end_line=20, evidence="span")
    llm_dup = _f(cat="maintainability", sev="Medium", src="llm", rule="llm/maintainability", line=12,
                 title="Duplicated logic with utils module", evidence="def load_users")
    llm_other = _f(cat="maintainability", sev="Medium", src="llm", rule="llm/maintainability", line=15,
                   title="Unclear variable name", evidence="x")
    kept, _ = scoring.consolidate([dup, llm_dup, llm_other], {"a.py": set(range(1, 30))})
    assert {f.title for f in kept} == {"t", "Unclear variable name"}


def test_llm_dup_claim_on_the_other_copy_also_absorbed():
    """Seen live: the scanner block is anchored on file A; the LLM flagged the copy in file B."""
    dup = _f(cat="duplication", sev="Low", rule="dup/block", path="A.tsx", line=9, end_line=15,
             evidence="A.tsx:9-15 ~ B.tsx:10-16")
    llm_dup = _f(cat="maintainability", sev="Low", src="llm", rule="llm/maintainability", path="B.tsx",
                 line=10, title="Duplicated formatPercent function", evidence="const formatPercent")
    kept, _ = scoring.consolidate([dup, llm_dup], {"A.tsx": set(range(1, 30)), "B.tsx": set(range(1, 30))})
    assert [f.rule for f in kept] == ["dup/block"]


def test_redact_masks_known_values_and_provider_patterns():
    from latest_ai_development.analyzers.secrets import redact, secret_values
    vals = secret_values([(1, 'const YIELD_API_TOKEN = "nv_live_9f3Kq2LmX8vR4tB7wZ1pE6sY";')])
    assert vals == ["nv_live_9f3Kq2LmX8vR4tB7wZ1pE6sY"]
    out = redact("Move nv_live_9f3Kq2LmX8vR4tB7wZ1pE6sY and AKIAIOSFODNN7EXAMPLQ to env", vals)
    assert "nv_live_9f3Kq2LmX8vR4tB7wZ1pE6sY" not in out and "AKIAIOSFODNN7EXAMPLQ" not in out
    assert redact(None, vals) is None


def test_dismissed_fingerprints_suppressed():
    f = _f()
    kept, suppressed = scoring.consolidate([f], {"a.py": {1}}, dismissed={f.fp})
    assert kept == [] and len(suppressed) == 1


def test_fingerprint_stable_across_line_moves():
    assert _f(line=1).fp == _f(line=40).fp
    assert _f(evidence="x").fp != _f(evidence="y").fp


def test_gate_blocks_only_on_code_or_verified_critical():
    llm_crit = _f(sev="Critical", src="llm")
    assert scoring.readiness([llm_crit], 50)[1] == "success"
    assert scoring.readiness([llm_crit.model_copy(update={"verified": True})], 50)[1] == "failure"
    assert scoring.readiness([_f(sev="Critical", src="code")], 50)[1] == "failure"
    assert scoring.readiness([_f(sev="High")], 90)[1] == "success"


def test_score_bounds_and_size_normalisation():
    many = [_f(sev="High") for _ in range(50)]
    assert scoring.score([], 10) == 100
    assert scoring.score(many, 10) == 0
    assert scoring.score([_f(sev="Medium")], 5000) > scoring.score([_f(sev="Medium")], 50)
    assert scoring.score([_f(sev="Critical", src="code")], 10) <= 40


# ---------- config ----------
def test_config_from_yaml_merges_and_rejects_garbage():
    cfg = ReviewConfig.from_yaml("mode: auto\nextra_ignore_globs: ['**/*.gen.py']\nlimits: {max_files: 5}")
    assert cfg.mode == "auto" and cfg.limits.max_files == 5 and "**/*.gen.py" in cfg.all_ignore_globs
    assert ReviewConfig.from_yaml("mode: yolo").mode == "propose"
    assert ReviewConfig.from_yaml("- not a mapping").mode == "propose"
    assert ReviewConfig.from_yaml(None).limits.max_files == 60


# ---------- MCP result parsing ----------
def _res(*items, err=False):
    return SimpleNamespace(content=list(items), is_error=err)


def test_parse_result_json_text_resource_and_error():
    from latest_ai_development.github.mcp_client import GitHubError
    assert parse_result(_res(SimpleNamespace(text='{"a": 1}'))) == {"a": 1}
    file_res = _res(SimpleNamespace(text="successfully downloaded text file"),
                    SimpleNamespace(text=None, resource=SimpleNamespace(text="print('hi')\n", blob=None)))
    assert parse_result(file_res) == "print('hi')\n"
    with pytest.raises(GitHubError, match="Bad credentials"):
        parse_result(_res(SimpleNamespace(text="401 Bad credentials"), err=True))
