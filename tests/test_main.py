import asyncio
from types import SimpleNamespace

import pytest

from site_monitor import main as cli
from site_monitor import network_inspector as ni
from site_monitor.agents.db_agent import Pick, Plan
from site_monitor.agents.factory import App
from site_monitor.agents.router import RouterOutput
from site_monitor.agents.summarizer import SummaryOut
from site_monitor.db import documents, monitors, notes
from site_monitor.db.storage import Storage
from test_parser_agent import FakeSandbox, finish, settings, tool, turn
from test_scenarios import ScriptedClient, Shop

O = RouterOutput


# a user who answers from a script: ask → answers, confirm → yes/no, choose → indexes
class ScriptedIO:
    def __init__(self, answers=(), confirms=(), choices=()):
        self.answers, self.confirms, self.choices, self.lines, self.asked = list(answers), list(confirms), list(choices), [], []

    def say(self, text=""): self.lines.append(str(text))
    def ask(self, prompt, secret=False): self.asked.append((prompt, secret)); return self.answers.pop(0)
    def confirm(self, prompt): self.lines.append(prompt); return self.confirms.pop(0)
    def choose(self, prompt, options): self.lines.append(prompt); return self.choices.pop(0)
    @property
    def text(self): return "\n".join(self.lines)


@pytest.fixture(autouse=True)
def no_dns(monkeypatch): monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))


@pytest.fixture
def w(tmp_path):
    client, shop = ScriptedClient(), Shop()
    app, st = App(settings(), client=client), Storage(tmp_path / "data", tmp_path / "attachments")
    io = ScriptedIO()
    return SimpleNamespace(client=client, shop=shop, app=app, st=st, io=io, s=cli.Session(app, st, io, sandbox=FakeSandbox(), fetch=shop.fetch()))


def build(w, objective="all products", other=(), reuse_check=False):
    plan = [Plan()] if reuse_check else []  # the site already has a parser: the DB agent asks whether to reuse it (here: no)
    w.client.script(parse=[O(intent="CREATE_MONITOR", url="shop.io/api", objective=objective, other_requests=list(other)), *plan], stream=[turn(finish(requested_fields=["name", "price"]))])
    return w.s.handle_text("watch shop.io/api for new products")


# ---- plain-language requests ----

def test_create_monitor_builds_and_shows_first_run(w):
    res = build(w)
    m = monitors.list_monitors(w.st)[0]
    assert res[0].outcome == "BUILD_PARSER" and m.parser_id and "Working on the parser" in w.io.text and "saved: Shop products" in w.io.text
    assert "success, 2 items from 1 page(s)" in w.io.text and w.client.done()


def test_router_question_is_asked_and_answered(w):
    w.io.answers = ["shop.io/api"]
    w.client.script(parse=[O(intent="CREATE_MONITOR", objective="all products", missing_fields=["url"], clarification_question="Which website?"),
                           O(intent="CREATE_MONITOR", url="shop.io/api", objective="all products")], stream=[turn(finish())])
    w.s.handle_text("watch for new products")
    assert w.io.asked[0] == ("Which website?", False) and monitors.list_monitors(w.st) and w.client.done()


def test_cancelled_question_stops(w):
    w.io.answers = [""]
    w.client.script(parse=[O(intent="CREATE_MONITOR", objective="x", missing_fields=["url"], clarification_question="Which website?")])
    assert w.s.handle_text("watch it") == [] and "Cancelled." in w.io.text and monitors.list_monitors(w.st) == []


def test_irrelevant_request_gets_an_explanation(w):
    w.client.script(parse=[O(intent="IRRELEVANT", clarification_question="I can monitor websites and build scrapers.")])
    assert w.s.handle_text("what is the capital of France?") == [] and "I can monitor websites" in w.io.text


def test_ambiguous_reference_lets_the_user_choose(w):
    build(w)
    build(w, objective="desk prices", reuse_check=True)
    first, second = monitors.list_monitors(w.st)
    w.io.choices = [1]
    w.client.script(parse=[O(intent="UPDATE_MONITOR", monitor_ref="the shop monitor", changes={"enabled": False}), Pick(choice="ambiguous", candidate_ids=[first.monitor_id, second.monitor_id])])
    w.s.handle_text("pause the shop monitor")
    assert not monitors.get_monitor(w.st, second.monitor_id).enabled and monitors.get_monitor(w.st, first.monitor_id).enabled


@pytest.mark.parametrize("yes", [True, False])
def test_delete_asks_for_confirmation(w, yes):
    build(w)
    mid = monitors.list_monitors(w.st)[0].monitor_id
    w.io.confirms = [yes]
    w.client.script(parse=[O(intent="DELETE_MONITOR", monitor_ref=mid)])
    w.s.handle_text("delete it")
    assert (monitors.list_monitors(w.st) == []) is yes and ("nothing was deleted" in w.io.text) is (not yes)


def test_other_requests_full_flow(w):
    w.client.script(parse=[O(intent="CREATE_MONITOR", url="shop.io/api", objective="all products", other_requests=["note: prices change on Mondays"])],
                    stream=[turn(finish())])
    # the second request is routed after the first finishes; script its routing now that the monitor id is known
    real = w.s.handle_text

    def scripted_handle(text, context=""):
        if context:
            mid = monitors.list_monitors(w.st)[0].monitor_id
            w.client.script(parse=[O(intent="ADD_NOTE", target_ref=mid, note_text="prices change on Mondays")])
            assert "Created monitor" in context  # the previous step's result is passed along
        return real(text, context)
    w.s.handle_text = scripted_handle
    results = scripted_handle("watch shop.io/api and note that prices change on Mondays")
    mid = monitors.list_monitors(w.st)[0].monitor_id
    assert [r.outcome for r in results] == ["BUILD_PARSER", "DONE"] and notes.get_notes(w.st, mid)[0].text == "prices change on Mondays"
    assert "Next: note: prices change on Mondays" in w.io.text and w.client.done()


def test_parser_agent_questions_go_to_the_user(w):
    w.io.answers = ["sid=abc"]
    w.client.script(parse=[O(intent="CREATE_MONITOR", url="shop.io/api", objective="all products")],
                    stream=[turn(tool("ask_user", kind="credential", question="Your session cookie?")), turn(finish())])
    w.s.handle_text("watch shop.io/api")
    assert w.io.asked == [("The parser agent asks: Your session cookie?", True)] and w.client.done()  # credentials are asked without echo


# ---- plain commands ----

def args(**kw): return SimpleNamespace(**{"id": None, "param": None, "limit": 10, "since": "7d", **kw})


def test_list_run_history_changes_report(w):
    build(w)
    mid = monitors.list_monitors(w.st)[0].monitor_id
    cli.cmd_list(w.s, args())
    assert mid in w.io.text and "last run success" in w.io.text and "python data/parsers/" in w.io.text
    w.shop.products = w.shop.products + [{"id": 3, "n": "Chair", "p": "45"}]
    w.client.script(parse=[SummaryOut(headline="A Chair was added for 45.")])
    cli.cmd_run(w.s, args(id=mid))
    assert "Summary: A Chair was added for 45." in w.io.text
    cli.cmd_history(w.s, args(id=mid))
    assert "A Chair was added for 45." in w.io.lines[-1] or any("A Chair" in l for l in w.io.lines[-3:])
    cli.cmd_changes(w.s, args(id=mid))
    assert "added" in w.io.lines[-1] and "https://shop.io/p/3" in w.io.lines[-1]
    w.client.script(parse=[SummaryOut(headline="One new product: Chair (45).")])
    cli.cmd_report(w.s, args(id=mid, since="24h"))
    assert "Summary: One new product: Chair (45)." in w.io.text and w.client.done()


def test_ingest_and_delete_commands(w, tmp_path):
    (tmp_path / "hint.md").write_text("prices are in p")
    cli.cmd_ingest(w.s, args(path=str(tmp_path / "hint.md"), kind="guidance", site="shop.io"))
    d = documents.list_documents(w.st)[0]
    w.io.confirms = [True]
    cli.cmd_delete(w.s, args(id=d.doc_id))
    assert documents.list_documents(w.st) == [] and f"Deleted document {d.doc_id}" in w.io.text


def test_errors_are_reported_not_raised(w):
    cli.dispatch(w.s, args(command="history", id="mon_00000000"))
    cli.dispatch(w.s, args(command="delete", id="nothing"))
    assert "No runs yet." in w.io.text and "Give a monitor" in w.io.text


def test_parse_since():
    assert cli.parse_since("2026-12-01") == "2026-12-01T00:00:00Z" and cli.parse_since("24h").endswith("Z")


def test_main_entry_lists(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SITE_MONITOR_DATA_DIR", str(tmp_path / "data"))
    assert cli.main(["list"]) == 0 and "No monitors yet." in capsys.readouterr().out
