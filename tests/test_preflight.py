"""M34: the collection self-check (ops/preflight.py), recollect's refusals (ops/recollect.py) and scripts/fabric.sh.
Nothing here reaches a database or the network: the subprocesses stop before either, or only read this machine's env file."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ops import preflight

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ENV = Path.home() / ".config" / "datafabric-publication" / "runtime.env"
PROXY_NAMES = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"]
GLOBAL_PROXY = "http://127.0.0.1:7890"
SERVICE_NO_PROXY = "localhost,127.0.0.1,::1,.gov.cn,.org.cn,.com.cn,.phirda.com"
needs_service_env = pytest.mark.skipif(
    not (RUNTIME_ENV.is_file() and (ROOT / ".venv/bin/python").exists()), reason="needs the service env file and the .venv")


@pytest.fixture
def clean_env(monkeypatch):
    for name in PROXY_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def routes(rows):
    return {row["watch_id"]: row["route"] for row in rows}


@pytest.mark.parametrize("host,expect", [
    ("nmpa.gov.cn", "direct"), ("cde.org.cn", "direct"), ("chictr.org.cn", "direct"), ("x.com.cn", "direct"),
    ("phirda.com", "direct"), ("www.phirda.com", "direct"),
    ("clinicaltrials.gov", "proxy"), ("fda.gov", "proxy"), ("ebi.ac.uk", "proxy"), ("hkexnews.hk", "proxy"),
    ("notphirda.com", "proxy"), ("gov.cn.example.com", "proxy"),
    ("rss_press", "n/a"),
])
def test_the_expectation_table(host, expect):
    assert preflight.expected_route(host) == expect


def test_every_catalog_watch_gets_a_row_and_a_non_host_group_passes(clean_env):
    from fetch.catalog import WATCHES

    rows = preflight.check_watches()
    assert [row["watch_id"] for row in rows] == [watch["id"] for watch in WATCHES]
    assert set(rows[0]) == {"watch_id", "host", "route", "expect", "ok"}
    press = [row for row in rows if row["host"] == "rss_press"]
    assert press and all(row["route"] == row["expect"] == "n/a" and row["ok"] for row in press)


def test_all_direct_fails_exactly_the_hosts_that_need_the_proxy(clean_env):
    rows = preflight.check_watches()
    assert {row["route"] for row in rows} <= {"direct", "n/a"}
    assert {row["watch_id"] for row in rows if not row["ok"]} == {row["watch_id"] for row in rows if row["expect"] == "proxy"}


def test_all_proxy_fails_exactly_the_domestic_hosts(clean_env):
    """The terminal of 2026-11-25: a global proxy and only localhost direct. NMPA 6, CDE 11 (23 since M35 added 12), ChiCTR 1, PhIRDA 4."""
    clean_env.setenv("HTTP_PROXY", GLOBAL_PROXY)
    clean_env.setenv("HTTPS_PROXY", GLOBAL_PROXY)
    clean_env.setenv("NO_PROXY", "localhost,127.0.0.1")
    rows = preflight.check_watches()
    bad = [row for row in rows if not row["ok"]]
    assert len(bad) >= 22
    assert {row["watch_id"] for row in bad} == {row["watch_id"] for row in rows if row["expect"] == "direct"}
    assert sum(row["watch_id"].startswith("nmpa-") for row in bad) == 6
    assert sum(row["watch_id"].startswith("cde-") for row in bad) == 25  # 11 + the 12 cde-xxgk-1-YYYY, cde-work, cde-other of M35-R2, + cde-hymlj of M57, + cde-ctr of M56
    assert sum(row["watch_id"].startswith("phirda-") for row in bad) == 4
    assert "chictr-list" in {row["watch_id"] for row in bad}


def test_the_service_environment_passes(clean_env):
    clean_env.setenv("HTTP_PROXY", GLOBAL_PROXY)
    clean_env.setenv("HTTPS_PROXY", GLOBAL_PROXY)
    clean_env.setenv("NO_PROXY", SERVICE_NO_PROXY)
    rows = preflight.check_watches()
    assert all(row["ok"] for row in rows)
    assert routes(rows)["nmpa-zhqyi"] == routes(rows)["cde-zdyz"] == routes(rows)["chictr-list"] == "direct"
    assert routes(rows)["ct-drug-trials"] == routes(rows)["fda-crl"] == "proxy"


def test_a_no_proxy_that_misses_one_domestic_suffix_is_caught(clean_env):
    clean_env.setenv("HTTPS_PROXY", GLOBAL_PROXY)
    clean_env.setenv("NO_PROXY", "localhost,.gov.cn,.phirda.com")  # .org.cn missing: CDE and ChiCTR go out through the proxy
    bad = {row["watch_id"] for row in preflight.check_watches() if not row["ok"]}
    assert "chictr-list" in bad and "cde-zdyz" in bad and "nmpa-zhqyi" not in bad


def test_main_prints_one_line_per_watch_then_the_summary_and_the_exit_code(clean_env, capsys):
    clean_env.setenv("HTTPS_PROXY", GLOBAL_PROXY)
    clean_env.setenv("NO_PROXY", SERVICE_NO_PROXY)
    assert preflight.main() == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[-1] == {"watches": len(lines) - 1, "bad": 0, "ok": True}
    clean_env.setenv("NO_PROXY", "localhost")
    assert preflight.main() == 1
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["ok"] is False and summary["bad"] >= 22


def run(args, **env):
    """A subprocess with a clean base: no proxy, no FABRIC_DB, no connection string, then `env` on top."""
    base = {k: v for k, v in os.environ.items() if k not in PROXY_NAMES + ["FABRIC_DB", "DATAFABRIC_DATABASE_URL"]}
    return subprocess.run(args, cwd=ROOT, env={**base, **env}, capture_output=True, text=True, timeout=120)


def last_json(result):
    return json.loads(result.stdout.strip().splitlines()[-1])


UNREACHABLE = "postgresql+psycopg://u:p@127.0.0.1:1/"


def test_recollect_without_fabric_db_is_refused_before_anything_else():
    result = run([sys.executable, "ops/recollect.py", "cde-ftjpz"], DATAFABRIC_DATABASE_URL=UNREACHABLE + "fabric")
    assert result.returncode == 2 and last_json(result) == {"error": "FABRIC_DB_required"}
    assert run([sys.executable, "ops/recollect.py"]).returncode == 2  # not even the missing watch id comes first


@pytest.mark.parametrize("name", ["atlas", "bioradar", "fabric_old", ""])
def test_recollect_refuses_other_databases(name):
    result = run([sys.executable, "ops/recollect.py", "cde-ftjpz"], FABRIC_DB=name,
                 DATAFABRIC_DATABASE_URL=UNREACHABLE + (name or "fabric"))
    assert result.returncode == 2 and "error" in last_json(result)
    assert "fetch" not in result.stderr  # no business module was imported


def test_recollect_refuses_when_the_connection_string_is_not_the_named_database():
    result = run([sys.executable, "ops/recollect.py", "cde-ftjpz"], FABRIC_DB="fabric_check",
                 DATAFABRIC_DATABASE_URL=UNREACHABLE + "fabric")
    assert result.returncode == 2 and last_json(result) == {"error": "FABRIC_DB_mismatch"}


def test_recollect_stops_on_a_failed_self_check_before_any_database_or_request():
    """The database address is unreachable and the global proxy is on: a connection or a request would show as another error."""
    result = run([sys.executable, "ops/recollect.py", "cde-ftjpz"], FABRIC_DB="fabric_check",
                 DATAFABRIC_DATABASE_URL=UNREACHABLE + "fabric_check", HTTPS_PROXY=GLOBAL_PROXY, NO_PROXY="localhost")
    assert result.returncode == 1
    assert last_json(result)["error"] == "preflight_failed" and last_json(result)["bad"] >= 22


def test_recollect_refuses_an_unknown_watch():
    result = run([sys.executable, "ops/recollect.py", "no-such-watch"], FABRIC_DB="fabric_check",
                 DATAFABRIC_DATABASE_URL=UNREACHABLE + "fabric_check")
    assert result.returncode == 2 and last_json(result)["error"] == "unknown_watch"


@needs_service_env
def test_fabric_sh_refuses_a_database_that_is_not_fabric_or_fabric_check():
    result = run(["scripts/fabric.sh", "run", "ops/preflight.py"], FABRIC_DB="atlas")
    assert result.returncode != 0 and result.stdout == ""
    assert "postgresql" not in result.stderr.lower()


@needs_service_env
def test_fabric_sh_run_prints_no_connection_string_or_token_and_ignores_the_terminal_proxy():
    result = run(["scripts/fabric.sh", "run", "ops/preflight.py"], HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost")
    assert result.returncode == 0 and last_json(result) == {"watches": len(preflight.WATCHES), "bad": 0, "ok": True}
    out = (result.stdout + result.stderr).lower()
    assert not any(word in out for word in ("postgresql://", "password", "token"))


@needs_service_env
@pytest.mark.parametrize("given,seen", [({}, "fabric"), ({"FABRIC_DB": "fabric_check"}, "fabric_check"),
                                         ({"FABRIC_DB": "fabric"}, "fabric")])
def test_fabric_sh_puts_the_named_database_in_the_connection_string(given, seen):
    """Reads one name out of the string in the child; nothing connects. -m and a script path both run."""
    code = "import os; print(os.environ['DATAFABRIC_DATABASE_URL'].rsplit('/', 1)[1], os.environ.get('FABRIC_DB', '-'))"
    result = run(["scripts/fabric.sh", "run", "-c", code], **given)
    assert result.returncode == 0 and result.stdout.split()[0] == seen
    assert run(["scripts/fabric.sh", "run", "-m", "ops.preflight"], **given).returncode == 0
