import re
from types import SimpleNamespace

import pytest

from site_monitor import main as cli
from site_monitor.agents.factory import App
from site_monitor.db import history, monitors, notes
from site_monitor.db import usage as usage_db
from site_monitor.db.models import Snapshot, SnapshotItem
from site_monitor.db.storage import Storage, new_id, now
from test_main import ScriptedIO
from test_parser_agent_live import SITE_WARNING

# The whole system through the CLI, as a user would drive it: plain-language requests (with a multi-action one),
# plain commands, a summarized change, a question, and a confirmed delete. One parser build (Opus) on chess.com.
pytestmark = [pytest.mark.live, pytest.mark.live_site]


class User(ScriptedIO):
    def ask(self, prompt, secret=False):  # questions from the router or the parser agent get a stock answer
        self.asked.append((prompt, secret))
        return self.answers.pop(0) if self.answers else "I have no more information; use your best judgement."


def args(**kw): return SimpleNamespace(**{"id": None, "param": None, "limit": 10, "since": "1h", **kw})


def test_whole_system_through_the_cli(tmp_path, record_property):
    app, st, io = App(), Storage(tmp_path / "data", tmp_path / "attachments"), User(confirms=[True])
    s = cli.Session(app, st, io, debug=True)  # also prints the usage table after each request and run
    try:
        # 1. one message, two actions: create (build + first run), then add a note
        results = s.handle_text("Track https://www.chess.com/member/magnuscarlsen blitz and bullet ratings daily, and add a note to it that ratings only change after games finish")
        print("\n" + io.text)
        assert [r.outcome for r in results][:1] == ["BUILD_PARSER"], io.text
        mons = monitors.list_monitors(st)
        if not mons or not mons[0].parser_id: pytest.fail(f"no monitor with a parser was created\n{SITE_WARNING}")
        mid = mons[0].monitor_id
        assert len(results) == 2 and results[1].outcome == "DONE" and any("games" in n.text for n in notes.get_notes(st, mid)), "the second action (note) should run"
        [t] = usage_db.list_traces(st)
        assert t.kind == "request" and {"router", "db_agent", "parser_build", "crawl"} <= {x.name for x in t.steps} and t.total.cost_usd > 0 and "Usage (request" in io.text
        first = history.list_runs(st, monitor_id=mid)[0]
        if first.status == "failed": pytest.fail(f"first run failed: {first.error_type} {first.error_message}\n{SITE_WARNING}")

        # 2. plain commands
        cli.cmd_list(s, args())
        assert mid in io.text and "last run success" in io.text

        # 3. plant an older snapshot (ratings 10 lower) so the next run sees a real change, then run: the summary comes from the live summarizer
        latest = history.latest_snapshot(st, mid)
        older = [SnapshotItem(key=i.key, data={k: (v - 10 if isinstance(v, int) and v > 1000 else v) for k, v in i.data.items()}) for i in latest.items]
        history.save_snapshot(st, Snapshot(monitor_id=mid, run_id=new_id("run"), parser_version=latest.parser_version, taken_at=now(), complete=True, items=older))
        cli.cmd_run(s, args(id=mid))
        run = history.list_runs(st, monitor_id=mid)[0]
        print("\n".join(io.lines[-6:]))
        assert run.summary and run.summary.source == "model", f"expected a model-written summary, got {run.summary}"
        said = " ".join([run.summary.headline, *run.summary.details]).replace(",", "")
        assert any(int(n) > 3000 for n in re.findall(r"\d{4}", said)), "the summary should mention the ratings"
        assert "blitz" in said.lower() and "bullet" in said.lower(), "the summary should say which rating is which"

        cli.cmd_history(s, args(id=mid))
        cli.cmd_report(s, args(id=mid, since="1h"))
        assert any("Summary:" in l for l in io.lines[-12:]) and "Usage (report" in io.text  # the report, then its usage table (debug)

        # 4. a question about stored data
        res = s.handle_text("What's Magnus's bullet rating on my chess monitor?")
        assert res and res[0].outcome == "ANSWER" and any(int(n) > 3000 for n in re.findall(r"\d{4}", res[0].answer.replace(",", ""))), res[0].answer if res else io.text

        # 5. confirmed delete
        res = s.handle_text("Delete the chess monitor")
        assert res and res[0].outcome == "DONE" and monitors.list_monitors(st) == []
    finally:
        traces = [t for t in usage_db.list_traces(st) if t.total]
        record_property("stats", {"cost_usd": round(sum(t.total.cost_usd for t in traces), 4), "seconds": round(sum(t.total.seconds for t in traces), 1)})
        for t in traces: print(f"trace {t.kind}: {t.total.seconds if t.total else 0:.1f}s ~${t.total.cost_usd if t.total else 0:.4f} {t.request[:60]}")
