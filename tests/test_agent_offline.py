"""
Offline tests for ai_stack_health_agent_v3.py.

No network, no API key, no API credits: web_search() is stubbed and Claude is
never called. Uses only the standard library, so it runs with:

    python3 -m unittest discover tests

Covers the code that turns a model response into scores and a saved report
(parsers, safety nets), the search-query budgets per tool, industry mapping,
the CLI menu, and the missing-key startup check. Each test names the bug or
invariant it protects.
"""

import contextlib
import io
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

# Import the agent from the repo root. If the Anthropic SDK isn't installed
# (e.g. a contributor running tests without full deps), stub it: these tests
# never reach the client.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import anthropic  # noqa: F401
except ImportError:
    _stub = types.ModuleType("anthropic")
    _stub.Anthropic = lambda *a, **k: None
    sys.modules["anthropic"] = _stub

import ai_stack_health_agent_v3 as asd  # noqa: E402


def quiet(fn, *args, **kwargs):
    """Run fn with stdout/stderr captured (safety nets print warnings)."""
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*args, **kwargs)


# ── Report fixtures ──────────────────────────────────────────────────────────

GOV_ALL_RATED = """## GOVERNANCE & COMPLIANCE HEALTH
Kana 2026 and Supermetrics 2026 baselines compared against findings.
**Vendor Access Continuity: HIGH** — single frontier vendor.
**Open-Weight Fallback: MEDIUM** — partial self-hosting.
**Cross-Border Exposure: LOW** — US-only inference.

## AI ORG HEALTH
Leadership: CAIO present.

## STRATEGIC RECOMMENDATIONS
82% expect agents to run 33%+ of routine decisions within 2 years (Kana).
"""


def report_with_governance(body: str, after: str = "## AI ORG HEALTH\nOrg notes.\n") -> str:
    return f"## GOVERNANCE & COMPLIANCE HEALTH\n{body}\n\n{after}\n## STRATEGIC RECOMMENDATIONS\nRecs.\n"


def governance_section(report: str) -> str:
    start = report.index("GOVERNANCE & COMPLIANCE HEALTH")
    return report[start:report.index("AI ORG HEALTH", start)]


# ── Parsers ──────────────────────────────────────────────────────────────────

class TestParseOverall(unittest.TestCase):

    def test_reads_canonical_line(self):
        self.assertEqual(asd.parse_overall_from_report("**OVERALL: 87/100** 🟢 Healthy"), 87)

    def test_ignores_previous_overall_in_delta_section(self):
        # Regression: the old leftmost match returned 84 from the delta line.
        text = ("SCORE DELTA\nPrevious Overall: 84/100 → Current Overall: 87/100\n\n"
                "CATEGORY SCORES\n**OVERALL: 87/100** 🟢 Healthy")
        self.assertEqual(asd.parse_overall_from_report(text), 87)

    def test_falls_back_to_last_match_without_emoji(self):
        text = "Previous OVERALL: 70/100\n...\nOVERALL: 42/100"
        self.assertEqual(asd.parse_overall_from_report(text), 42)

    def test_returns_none_when_absent(self):
        self.assertIsNone(asd.parse_overall_from_report("no score here"))


class TestParseScores(unittest.TestCase):

    def test_extracts_category_and_governance_rows(self):
        text = ("1. GenAI / LLMs          ██████████░░ 11/13  [Confidence: H]\n"
                "8. Governance Maturity   ██████░░░░░░ 5/9   [Confidence: M]\n")
        scores = asd.parse_scores_from_report(text)
        self.assertEqual(scores["GenAI / LLMs"], {"score": 11, "total": 13, "conf": "H"})
        self.assertEqual(scores["Governance Maturity"], {"score": 5, "total": 9, "conf": "M"})


class TestComputeDelta(unittest.TestCase):

    def test_symbols_and_missing_previous(self):
        cur = {"A": {"score": 10}, "B": {"score": 5}, "C": {"score": 7}, "New": {"score": 3}}
        prev = {"A": {"score": 8}, "B": {"score": 6}, "C": {"score": 7}}
        d = asd.compute_delta(cur, prev)
        self.assertEqual(d["A"], {"diff": 2, "symbol": "▲"})
        self.assertEqual(d["B"], {"diff": -1, "symbol": "▼"})
        self.assertEqual(d["C"]["symbol"], "──")
        self.assertNotIn("New", d)


# ── Safety nets ──────────────────────────────────────────────────────────────

class TestGovernanceBenchmarkNet(unittest.TestCase):

    def test_unchanged_when_cited_in_governance(self):
        self.assertEqual(quiet(asd.ensure_governance_benchmark_line, GOV_ALL_RATED), GOV_ALL_RATED)

    def test_inserts_when_missing(self):
        out = quiet(asd.ensure_governance_benchmark_line, report_with_governance("No citations."))
        self.assertIn("Benchmark Comparator (auto-inserted)", governance_section(out))

    def test_citation_outside_governance_does_not_count(self):
        # Regression: a whole-report check let a Peer Benchmarking mention
        # suppress the Governance insertion.
        report = report_with_governance(
            "No citations.", after="## PEER BENCHMARKING\nPer Kana and Supermetrics...\n")
        out = quiet(asd.ensure_governance_benchmark_line, report)
        self.assertIn("auto-inserted", out[:out.index("PEER BENCHMARKING")])

    def test_no_heading_is_noop(self):
        self.assertEqual(quiet(asd.ensure_governance_benchmark_line, "no sections"), "no sections")


class TestModelProvenanceNet(unittest.TestCase):

    def test_unchanged_when_all_three_rated(self):
        self.assertEqual(quiet(asd.ensure_model_provenance_lines, GOV_ALL_RATED), GOV_ALL_RATED)

    def test_missing_factor_recorded_as_unknown(self):
        body = ("**Vendor Access Continuity: HIGH**\n"
                "**Open-Weight Fallback: MEDIUM**\n")
        out = quiet(asd.ensure_model_provenance_lines, report_with_governance(body))
        self.assertIn("**Cross-Border Exposure: Unknown**", out)
        self.assertNotIn("**Vendor Access Continuity: Unknown**", out)

    def test_unrated_factor_cannot_borrow_next_rating(self):
        # Regression guard: without the next-factor bound, Open-Weight Fallback
        # would pick up Cross-Border Exposure's "LOW" and wrongly pass.
        body = ("**Vendor Access Continuity: HIGH**\n"
                "**Open-Weight Fallback** — not discussed in sources.\n"
                "**Cross-Border Exposure: LOW**\n")
        out = quiet(asd.ensure_model_provenance_lines, report_with_governance(body))
        self.assertIn("**Open-Weight Fallback: Unknown**", out)

    def test_tolerates_separator_variants(self):
        body = ("Vendor Access Continuity | HIGH\n"
                "Open Weight Fallback | LOW\n"
                "Cross — Border Exposure | MEDIUM\n")
        report = report_with_governance(body)
        self.assertEqual(quiet(asd.ensure_model_provenance_lines, report), report)


class TestAgenticTrajectoryNet(unittest.TestCase):

    def test_unchanged_when_stat_present_with_numeral_years(self):
        # Regression: a literal "two years" check missed "2 years" and duplicated the note.
        self.assertEqual(quiet(asd.ensure_agentic_trajectory_line, GOV_ALL_RATED), GOV_ALL_RATED)

    def test_inserts_after_strategic_recommendations(self):
        out = quiet(asd.ensure_agentic_trajectory_line, report_with_governance("x"))
        tail = out[out.index("STRATEGIC RECOMMENDATIONS"):]
        self.assertIn("Forward-Looking Note (auto-inserted)", tail)

    def test_unrelated_33_percent_does_not_count(self):
        out = quiet(asd.ensure_agentic_trajectory_line,
                    report_with_governance("Revenue grew 33% over two years."))
        self.assertIn("auto-inserted", out)


# ── Search-query budgets ─────────────────────────────────────────────────────

class TestQueryBudgets(unittest.TestCase):
    """Each tool slices its query list; enrich_queries() appends intel queries
    after the base list, so a slice that's too tight silently drops them."""

    def run_tool_counting(self, tool, company, industry):
        seen = []
        with mock.patch.object(asd, "web_search", side_effect=lambda q, *a, **k: seen.append(q) or "stub"):
            quiet(asd.run_tool, tool, {"company_name": company, "industry": industry})
        return seen

    def test_benchmark_keeps_intel_queries_for_preloaded_company(self):
        # Regression: fixed [:6] dropped every intel query for mapped sectors.
        intel = asd.get_company_intel("NVIDIA")
        self.assertTrue(intel, "fixture assumes NVIDIA is pre-loaded")
        seen = self.run_tool_counting("benchmark_against_peers", "NVIDIA", intel.get("industry", ""))
        self.assertEqual(len(seen), 8)
        self.assertTrue(any("NVIDIA" in q and "competitors" not in q for q in seen[6:]))

    def test_benchmark_mapped_sector_without_intel(self):
        seen = self.run_tool_counting("benchmark_against_peers", "Acme Widgets", "fintech payments")
        self.assertEqual(len(seen), 6)  # 4 base + 2 fintech hints

    def test_benchmark_default_sector_without_intel(self):
        seen = self.run_tool_counting("benchmark_against_peers", "Acme Widgets", "manufacturing")
        self.assertEqual(len(seen), 4)  # default sector has no hints

    def test_governance_runs_all_ten_queries(self):
        # Regression: 10 queries against a [:7] slice dropped the AI Org Health
        # and provenance searches.
        seen = self.run_tool_counting("audit_governance_and_ownership", "Acme Widgets", "fintech")
        self.assertEqual(len(seen), 10)
        self.assertTrue(any("data residency" in q for q in seen))

    def test_generic_mode_makes_no_searches(self):
        for tool in ("detect_ai_stack", "benchmark_against_peers"):
            self.assertEqual(self.run_tool_counting(tool, "Generic", ""), [], tool)


# ── Industry mapping ─────────────────────────────────────────────────────────

class TestIndustrySlug(unittest.TestCase):

    def test_social_media_beats_media(self):
        # "social media" contains "media"; order in the mapping must keep it first.
        self.assertEqual(asd.detect_industry_slug("X", {"industry": "Social media platform"}), "social_media")

    def test_known_and_default(self):
        self.assertEqual(asd.detect_industry_slug("X", {}, "neobank"), "fintech")
        self.assertEqual(asd.detect_industry_slug("X", {}, "industrial machinery"), "default")

    def test_every_mapped_slug_exists_in_value_map(self):
        for slug in ("fintech", "healthcare", "ecommerce", "marketing_martech", "social_media",
                     "media", "enterprise_software", "semiconductors", "logistics", "telecom", "default"):
            self.assertIn(slug, asd.INDUSTRY_VALUE_MAP, slug)


# ── CLI menu and startup ─────────────────────────────────────────────────────

class TestModeMenu(unittest.TestCase):

    def choose(self, answer):
        # A key is set: audit modes are gated on it (see TestModeMenuWithoutKey).
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), \
                mock.patch.object(asd, "RICH", False), \
                mock.patch("builtins.input", return_value=answer):
            return quiet(asd.prompt_mode)

    def test_history_and_exit_reachable(self):
        # Regression: the menu accepted only 1/2/3, so main()'s history and
        # quit branches were unreachable.
        for answer in ("4", "h", "history"):
            self.assertEqual(self.choose(answer), ("history", "history"), answer)
        for answer in ("5", "q", "quit", "exit"):
            self.assertEqual(self.choose(answer), ("quit", "quit"), answer)

    def test_generic(self):
        self.assertEqual(self.choose("3"), ("Generic", "generic"))

    def test_company_modes_ask_for_name_with_key(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), \
                mock.patch.object(asd, "RICH", False), \
                mock.patch("builtins.input", side_effect=["1", "Acme Widgets"]):
            self.assertEqual(quiet(asd.prompt_mode), ("Acme Widgets", "own"))


class TestModeMenuWithoutKey(unittest.TestCase):
    """Choosing an audit mode without a key shows the help and redisplays the
    menu, before asking for a company name. It must not exit: history and exit
    stay reachable. side_effect lists (not return_value) so a regression fails
    with StopIteration instead of looping forever."""

    def run_menu(self, answers):
        err = io.StringIO()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True), \
                mock.patch.object(asd, "RICH", False), \
                mock.patch("builtins.input", side_effect=answers) as inp, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            result = asd.prompt_mode()
        return result, inp.call_count, err.getvalue()

    def test_audit_choice_shows_help_and_redisplays_menu(self):
        # "2" would normally ask for a company name; "5" is the second menu pass.
        result, asked, err = self.run_menu(["2", "5"])
        self.assertEqual(result, ("quit", "quit"))
        self.assertEqual(asked, 2, "company name must not be requested without a key")
        self.assertIn("ANTHROPIC_API_KEY is not set", err)

    def test_every_audit_choice_is_gated(self):
        for choice in ("1", "2", "3"):
            result, asked, err = self.run_menu([choice, "4"])
            self.assertEqual(result, ("history", "history"), choice)
            self.assertEqual(asked, 2, choice)
            self.assertIn("ANTHROPIC_API_KEY is not set", err, choice)

    def test_history_and_exit_need_no_key(self):
        for choice, expected in (("4", ("history", "history")), ("5", ("quit", "quit"))):
            result, asked, err = self.run_menu([choice])
            self.assertEqual(result, expected)
            self.assertEqual(err, "", "no key message for history/exit")

    def test_help_repeats_on_each_attempt(self):
        _, asked, err = self.run_menu(["1", "2", "3", "5"])
        self.assertEqual(asked, 4)
        self.assertEqual(err.count("ANTHROPIC_API_KEY is not set"), 3)


def env_without_credentials():
    return {k: v for k, v in os.environ.items()
            if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}


class TestHasApiKey(unittest.TestCase):
    """One source of truth for "is a credential set"; the CLI, dashboard and
    MCP server all call it."""

    def test_false_when_neither_set(self):
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            self.assertFalse(asd.has_api_key())

    def test_true_for_either_credential(self):
        for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            with mock.patch.dict(os.environ, {var: "x"}, clear=True):
                self.assertTrue(asd.has_api_key(), var)

    def test_empty_string_counts_as_unset(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}, clear=True):
            self.assertFalse(asd.has_api_key())

    def test_never_prints_or_exits(self):
        # Safe in the MCP server, where stdout carries the JSON-RPC protocol.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                asd.has_api_key()
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_require_api_key_follows_has_api_key(self):
        with mock.patch.object(asd, "has_api_key", return_value=True):
            asd.require_api_key()  # must not raise
        with mock.patch.object(asd, "has_api_key", return_value=False), \
                mock.patch.object(asd, "RICH", False):
            with self.assertRaises(SystemExit):
                quiet(asd.require_api_key)


class TestMenuWithoutKey(unittest.TestCase):
    """main() itself no longer checks the key (the menu does, see
    TestModeMenuWithoutKey), so history and exit work without one.
    Regression: a check ahead of the menu made option 4 exit with the key
    error even though --history worked."""

    def run_main(self, menu_answers):
        history = mock.Mock()
        run_agent = mock.Mock()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True), \
                mock.patch.object(sys, "argv", ["asd"]), \
                mock.patch.object(asd, "init_db"), \
                mock.patch.object(asd, "RICH", False), \
                mock.patch.object(asd, "prompt_mode", side_effect=menu_answers), \
                mock.patch.object(asd, "show_history", history), \
                mock.patch.object(asd, "get_last_report", return_value=None), \
                mock.patch.object(asd, "run_agent", run_agent):
            try:
                quiet(asd.main)
                code = None
            except SystemExit as e:
                code = e.code
        return code, history, run_agent

    def test_history_then_exit_work_without_key(self):
        code, history, run_agent = self.run_main([("history", "history"), ("quit", "quit")])
        self.assertIsNone(code)
        history.assert_called_once()
        run_agent.assert_not_called()


class TestRequireApiKey(unittest.TestCase):

    def test_exits_cleanly_without_credentials(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(asd, "RICH", False):
            with self.assertRaises(SystemExit) as cm:
                quiet(asd.require_api_key)
        self.assertEqual(cm.exception.code, 1)

    def test_passes_with_either_credential(self):
        for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            with mock.patch.dict(os.environ, {var: "x"}, clear=True):
                asd.require_api_key()  # must not raise


# ── Dashboard and MCP server without a key ───────────────────────────────────

def _import_fresh(module_name, workdir=None):
    """Import a repo module, restoring cwd afterwards.

    dashboard_server seeds a DB in the cwd at import, and mcp_server.server
    chdirs into the repo root. Neither may leak into the other tests.
    """
    cwd = os.getcwd()
    try:
        if workdir:
            os.chdir(workdir)
        sys.modules.pop(module_name, None)
        return __import__(module_name, fromlist=["_"])
    finally:
        os.chdir(cwd)


try:
    import flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:
    HAVE_FLASK = False

try:
    import mcp  # noqa: F401
    HAVE_MCP = True
except ImportError:
    HAVE_MCP = False


@unittest.skipUnless(HAVE_FLASK, "flask not installed")
class TestDashboardWithoutKey(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.calls = []
        cls.scheduled = []

        class FakeScheduler:
            def start(self_inner): pass
            def run_now(self_inner, sid):
                cls.calls.append(sid)
                return True
            def schedule(self_inner, company, *a, **k):
                cls.scheduled.append(company)
                return {"company": company}

        fake = types.ModuleType("scheduler")
        fake.get_scheduler = lambda: FakeScheduler()
        # Stub the scheduler: the real one starts a background thread that
        # could run due audits. Import with no credentials to capture the
        # startup warning.
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"scheduler": fake}), \
                mock.patch.dict(os.environ, env_without_credentials(), clear=True), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            cls.dash = _import_fresh("dashboard_server", cls._tmp.name)
        cls.startup_stderr = err.getvalue()
        cls.client = cls.dash.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_startup_warns_on_stderr_and_keeps_running(self):
        self.assertIn("ANTHROPIC_API_KEY is not set", self.startup_stderr)
        self.assertEqual(self.startup_stderr.strip().count("\n"), 0, "expected one warning line")

    def test_audit_route_returns_503_json_without_key(self):
        self.calls.clear()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            resp = self.client.post("/api/scheduler/schedule/abc/run")
        self.assertEqual(resp.status_code, 503)
        body = resp.get_json()
        self.assertIn("no Anthropic API key", body["error"])
        self.assertIn("export ANTHROPIC_API_KEY", body["how_to_fix"])
        self.assertEqual(self.calls, [], "no audit may start without a key")

    def test_add_schedule_returns_503_without_key(self):
        # A schedule saved without a key would fail every time it came due.
        self.scheduled.clear()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            resp = self.client.post("/api/scheduler/schedule", json={"company": "Acme"})
        self.assertEqual(resp.status_code, 503)
        self.assertIn("export ANTHROPIC_API_KEY", resp.get_json()["how_to_fix"])
        self.assertEqual(self.scheduled, [], "nothing may be saved without a key")

    def test_add_schedule_works_with_key(self):
        self.scheduled.clear()
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}, clear=True):
            resp = self.client.post("/api/scheduler/schedule", json={"company": "Acme"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.scheduled, ["Acme"])

    def test_audit_route_runs_with_key(self):
        self.calls.clear()
        with mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "x"}, clear=True):
            resp = self.client.post("/api/scheduler/schedule/abc/run")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.calls, ["abc"])

    def test_data_routes_work_without_key(self):
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            self.assertEqual(self.client.get("/api/summary").status_code, 200)


@unittest.skipUnless(HAVE_MCP, "mcp not installed")
class TestMcpWithoutKey(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = _import_fresh("mcp_server.server")

    def test_run_audit_returns_clear_error_without_key(self):
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True), \
                mock.patch.object(self.srv.engine, "run_agent") as run_agent:
            with self.assertRaises(self.srv.ToolError) as cm:
                self.srv._tool_run_audit({"stack": {"name": "Acme Widgets"}})
        self.assertIn("ANTHROPIC_API_KEY", str(cm.exception))
        run_agent.assert_not_called()

    def test_list_benchmarks_works_without_key(self):
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True):
            self.assertIsInstance(self.srv._tool_list_benchmarks({}), dict)

    def test_startup_warning_goes_to_stderr_only(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env_without_credentials(), clear=True), \
                mock.patch.object(self.srv.asyncio, "run", side_effect=lambda coro: coro.close()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.srv.main()
        self.assertEqual(out.getvalue(), "", "stdout carries JSON-RPC; it must stay empty")
        self.assertIn("ANTHROPIC_API_KEY is not set", err.getvalue())


if __name__ == "__main__":
    unittest.main()
