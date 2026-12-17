"""Request-input taint escalation: injection sinks fed by HTTP input are Critical deterministically."""

import pytest

from latest_ai_development.analyzers import patterns

PR1_SERVER = [  # the real lines from the NOVA-YIELD-FRONTEND test PR
    (101, 'app.get("/api/yields/summary", (req, res) => {'),
    (102, '  const pool = req.query.pool || "all";'),
    (103, "  const report = execSync(`./scripts/yield-report.sh ${pool}`, {"),
]


def sev_of(lang, lines, rule):
    return next(f.sev for f in patterns.scan("f", lang, lines) if f.rule == f"pattern/{rule}")


def test_pr1_command_injection_is_critical_via_variable():
    found = [f for f in patterns.scan("server.js", "javascript", PR1_SERVER) if f.rule == "pattern/child-process-exec"]
    assert found and found[0].sev == "Critical" and found[0].line == 103
    assert "request input" in found[0].title


@pytest.mark.parametrize("lang,lines,rule", [
    ("javascript", [(1, "const { id, name: n } = req.params;"), (2, "db.query(`SELECT * FROM t WHERE id = ${id}`)")],
     "sql-template"),
    ("javascript", [(1, "exec(`ls ${req.body.dir}`)")], "child-process-exec"),
    ("python", [(1, "uid = request.args.get('id')"), (2, "q = 'x' + uid"),
                (3, 'cur.execute(f"SELECT * FROM t WHERE id = {q}")')], "sql-fstring"),   # 2nd-order taint
    ("python", [(1, "subprocess.run(request.form['cmd'], shell=True)")], "shell-true"),
])
def test_tainted_sinks_escalate(lang, lines, rule):
    assert sev_of(lang, lines, rule) == "Critical"


@pytest.mark.parametrize("lang,lines,rule", [
    # sanitised input does not taint
    ("javascript", [(1, "const id = parseInt(req.params.id, 10);"), (2, "db.query(`SELECT * FROM t WHERE id = ${id}`)")],
     "sql-template"),
    ("python", [(1, "uid = int(request.args['id'])"), (2, 'cur.execute(f"SELECT * FROM t WHERE id = {uid}")')],
     "sql-fstring"),
    # no request input at all: stays at the base severity
    ("javascript", [(1, "const dir = config.root;"), (2, "exec(`ls ${dir}`)")], "child-process-exec"),
])
def test_untainted_sinks_keep_base_severity(lang, lines, rule):
    assert sev_of(lang, lines, rule) == "High"
