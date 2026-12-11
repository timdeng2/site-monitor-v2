import json

import pytest
from pydantic import ValidationError

from site_monitor.agents.factory import App, LLMRefusal, load_settings
from site_monitor.agents.router import RouterError, RouterOutput, route, validate
from fakes import FakeClient, reply

O = RouterOutput

# one valid output per intent, as the router should hand it to the DB agent
VALID = {
    "create monitor": O(intent="CREATE_MONITOR", url="acme.io/careers", objective="new backend jobs", schedule="daily"),
    "update monitor": O(intent="UPDATE_MONITOR", monitor_ref="the pricing monitor", changes={"enabled": False}),
    "update via attachment": O(intent="UPDATE_MONITOR", monitor_ref="mon_3f2a", attachments=["~/notes/acme.txt"]),
    "delete monitor": O(intent="DELETE_MONITOR", monitor_ref="mon_3f2a"),
    "create parser": O(intent="CREATE_PARSER", url="shop.example.com/sale", objective="every product name and price"),
    "revise parser": O(intent="REVISE_PARSER", parser_ref="my Indeed script", request="also extract the salary"),
    "delete parser": O(intent="DELETE_PARSER", parser_ref="prs_91bc"),
    "run now": O(intent="RUN_NOW", target_ref="the job board one", params=[{"name": "location", "value": "Seattle"}]),
    "add note": O(intent="ADD_NOTE", target_ref="the Acme site", note_text="don't scrape on weekends", note_category="caution"),
    "query": O(intent="QUERY", question="What changed on the job board this week?", monitor_ref="the job board"),
    "ingest document": O(intent="INGEST_DOCUMENT", document_path="~/notes/shop.txt", site_ref="shop.example.com", kind="guidance"),
    "delete document": O(intent="DELETE_DOCUMENT", document_ref="my resume"),
    "irrelevant": O(intent="IRRELEVANT", clarification_question="I can monitor websites, build scrapers, and answer questions about them."),
    "clarification": O(intent="CREATE_MONITOR", objective="new posts", missing_fields=["url"], clarification_question="Which website should I monitor?"),
    "with instructions": O(intent="CREATE_PARSER", url="books.example.com", objective="titles and prices", instructions="price is in span.price-now"),
    "with other requests": O(intent="CREATE_PARSER", url="shop.example.com/sale", objective="prices", other_requests=["run the shop.example.com/sale parser now", "add a note for shop.example.com: rate limits"]),
}

INVALID = {
    "required field silently empty": (O(intent="CREATE_MONITOR", objective="new posts"), "requires 'url'"),
    "field from another intent": (O(intent="DELETE_MONITOR", monitor_ref="mon_1", document_path="~/x.txt"), "'document_path' does not belong"),
    "missing_fields without a question": (O(intent="RUN_NOW", missing_fields=["target_ref"]), "clarification_question must ask"),
    "unknown missing field": (O(intent="QUERY", question="q", missing_fields=["url"], clarification_question="?"), "'url', which is not a field"),
    "update with nothing to change": (O(intent="UPDATE_MONITOR", monitor_ref="mon_1"), "at least one entry"),
    "empty changes object": (O(intent="UPDATE_MONITOR", monitor_ref="mon_1", changes={}), "at least one entry"),
    "whitespace-only value": (O(intent="DELETE_PARSER", parser_ref="  "), "requires 'parser_ref'"),
    "irrelevant without explanation": (O(intent="IRRELEVANT"), "IRRELEVANT needs a clarification_question"),
    "irrelevant with content": (O(intent="IRRELEVANT", url="example.com", clarification_question="?"), "'url' does not belong"),
    "instructions on wrong intent": (O(intent="DELETE_MONITOR", monitor_ref="mon_1", instructions="be careful"), "'instructions' does not belong"),
    "blank other request": (O(intent="DELETE_MONITOR", monitor_ref="mon_1", other_requests=[" "]), "blank entries"),
    "asks for an optional field": (O(intent="CREATE_MONITOR", url="chess.com/member/x", objective="ratings", missing_fields=["schedule"], clarification_question="How often?"), "'schedule' is optional"),
}


@pytest.mark.parametrize("out", VALID.values(), ids=VALID.keys())
def test_valid_outputs_pass(out):
    assert validate(out) == []


@pytest.mark.parametrize("out,error", INVALID.values(), ids=INVALID.keys())
def test_invalid_outputs_are_caught(out, error):
    assert any(error in e for e in validate(out))


def test_intent_is_always_required():
    with pytest.raises(ValidationError): O()
    with pytest.raises(ValidationError): O(intent="")


# the API rejects schemas with >16 nullable/union params, and many optional keys make it "too complex"
def test_schema_fits_api_limits():
    schema = RouterOutput.model_json_schema()
    s = json.dumps(schema)
    assert s.count("anyOf") + s.count('"type": [') <= 16
    assert schema["required"] == list(schema["properties"])
    assert schema["$defs"]["MonitorChanges"]["required"] == list(schema["$defs"]["MonitorChanges"]["properties"])


def test_complete_vs_needs_user():
    assert VALID["create monitor"].is_complete and VALID["with other requests"].is_complete
    assert not VALID["clarification"].is_complete
    assert not VALID["irrelevant"].is_complete
    assert VALID["run now"].params_dict() == {"location": "Seattle"}


def make_app(*responses): return App(load_settings(), client=FakeClient(*responses))


def test_route_returns_valid_output_on_first_try():
    app = make_app(reply(VALID["delete monitor"]))
    assert route(app, "Delete mon_3f2a") == VALID["delete monitor"]
    assert len(app.client.calls) == 1 and app.client.calls[0]["model"] == "claude-haiku-5-5"


def test_route_retries_with_the_error_fed_back():
    app = make_app(reply(INVALID["required field silently empty"][0]), reply(VALID["clarification"]))
    assert route(app, "Monitor this site for new posts") == VALID["clarification"]
    retry_msgs = app.client.calls[1]["messages"]
    assert retry_msgs[1]["role"] == "assistant" and "requires 'url'" in retry_msgs[2]["content"]


def test_route_gives_up_after_max_retries():
    bad = INVALID["irrelevant without explanation"][0]
    app = make_app(*[reply(bad)] * 3)
    with pytest.raises(RouterError, match="after 3 attempts"): route(app, "hello")
    assert len(app.client.calls) == 3


def test_route_retries_after_truncation():
    app = make_app(reply(stop="max_tokens"), reply(VALID["query"]))
    assert route(app, "What changed on the job board this week?") == VALID["query"]


def test_route_does_not_retry_a_refusal():
    app = make_app(reply(stop="refusal"), reply(VALID["query"]))
    with pytest.raises(LLMRefusal): route(app, "...")
    assert len(app.client.calls) == 1


def test_clarification_answer_is_sent_as_one_conversation():
    app = make_app(reply(VALID["create monitor"]))
    convo = [{"role": "user", "content": "Monitor this site for new backend jobs daily"}, {"role": "assistant", "content": "Which website should I monitor?"}, {"role": "user", "content": "acme.io/careers"}]
    assert route(app, convo).is_complete
    assert app.client.calls[0]["messages"] == convo


# ---- real API calls: pytest -m live ----

LIVE = [
    ("Watch https://example.com/pricing and tell me when prices change", "CREATE_MONITOR", {"url": "https://example.com/pricing"}),
    ("Check acme.io/careers daily for new backend jobs", "CREATE_MONITOR", {"url": "acme.io/careers"}),
    ("Pause the pricing monitor", "UPDATE_MONITOR", {}),
    ("Delete mon_3f2a", "DELETE_MONITOR", {"monitor_ref": "mon_3f2a"}),
    ("Make me a script that pulls every product name and price from shop.example.com/sale", "CREATE_PARSER", {"url": "shop.example.com/sale"}),
    ("Update my Indeed script to also grab the salary", "REVISE_PARSER", {}),
    ("Delete the script prs_91bc", "DELETE_PARSER", {"parser_ref": "prs_91bc"}),
    ("Run the job board one now, but for Seattle", "RUN_NOW", {}),
    ("Note for the Acme site: don't scrape it on weekends", "ADD_NOTE", {"note_category": "caution"}),
    ("What changed on the job board this week?", "QUERY", {}),
    ("Add my resume at ~/Documents/resume.pdf", "INGEST_DOCUMENT", {"document_path": "~/Documents/resume.pdf", "kind": "reference"}),
    ("Remove my resume", "DELETE_DOCUMENT", {}),
]


@pytest.mark.live
@pytest.mark.parametrize("text,intent,fields", LIVE, ids=[i for _, i, _ in LIVE])
def test_live_intents(text, intent, fields):
    out = route(App(), text)
    assert out.intent == intent and out.is_complete
    for k, v in fields.items(): assert getattr(out, k) == v


@pytest.mark.live
def test_live_missing_url_asks_user():
    out = route(App(), "Monitor this site for new posts")
    assert out.intent == "CREATE_MONITOR" and "url" in out.missing_fields and out.clarification_question


# long, run-on, and badly written prompts: (id, prompt, expected intent, extra check on the output)
MESSY = [
    ("scheduled script is a monitor", "Create a script to locate new product dropping at https://shop.example.com/new every friday morning at 8am using the cookies that should already be stored on file.",
     "CREATE_MONITOR", lambda o: o.url == "https://shop.example.com/new" and o.schedule and "cookie" in o.instructions.lower() and not o.other_requests),
    ("scheduled script without url", "Create a script to locate new product dropping at this url every friday morning at 8am using the cookies that should already be stored on file.",
     "CREATE_MONITOR", lambda o: "url" in o.missing_fields and o.clarification_question),
    ("casual one-off scraper", "hey so i want u to make me a scraper thing for shop.example.com/sale that gets all the prices n names, dont need it daily or nothing just the once",
     "CREATE_PARSER", lambda o: o.url == "shop.example.com/sale" and not o.other_requests),
    ("hint stays one request", "create a parser for books.example.com/new that gets the title author and price and a good hint is that the real price is inside the span with class price-now not the crossed out one",
     "CREATE_PARSER", lambda o: "price-now" in o.instructions and not o.other_requests),
    ("run-on pause request", "ok so the pricing one i set up before can u make it stop for now i dont want it running til i say so",
     "UPDATE_MONITOR", lambda o: o.changes.enabled is False),
    ("misspelled revise request", "the indeed scraper i made is mising salarys can you fix it so it gets the salary and also the company rating thx",
     "REVISE_PARSER", lambda o: "salar" in o.request.lower()),
    ("rambling query", "what did my job board monitor find since monday like were there any new postings or did some of them get taken down or what",
     "QUERY", lambda o: not o.other_requests),
]


@pytest.mark.live
@pytest.mark.parametrize("text,intent,check", [m[1:] for m in MESSY], ids=[m[0] for m in MESSY])
def test_live_messy_prompts(text, intent, check):
    out = route(App(), text)
    assert out.intent == intent, out
    assert check(out), out


# several actions in one message: create must be routed first whatever order they were written in
MULTI = [
    ("create, run, note", "create a parser for shop.example.com/sale that gets product names and prices, run it now and add a note for the site that it rate limits after a few requests"),
    ("note, run, then create", "add a note that shop.example.com rate limits after a few requests and run it right away, but before all that make me a parser for shop.example.com/sale that grabs names and prices"),
]


@pytest.mark.live
@pytest.mark.parametrize("text", [m[1] for m in MULTI], ids=[m[0] for m in MULTI])
def test_live_multiple_actions_create_first(text):
    out = route(App(), text)
    assert out.intent == "CREATE_PARSER" and out.url == "shop.example.com/sale", out
    rest = [r.lower() for r in out.other_requests]
    assert len(rest) == 2, out
    assert any("run" in r for r in rest) and any("note" in r for r in rest), out


# IRRELEVANT must catch off-topic prompts without swallowing borderline tool requests
IRRELEVANT_CASES = [
    ("capital of France", "What is the capital of France?", True),
    ("poem", "write me a short poem about the ocean", True),
    ("capital of France from a page", "what's the capital of France according to https://en.wikipedia.org/wiki/France", False),
    ("stored-results question", "did anything change on my pricing tracker", False),
    ("live price lookup", "how much does the iphone cost on apple.com right now", False),
]


@pytest.mark.live
@pytest.mark.parametrize("text,irrelevant", [c[1:] for c in IRRELEVANT_CASES], ids=[c[0] for c in IRRELEVANT_CASES])
def test_live_irrelevant_vs_borderline(text, irrelevant):
    out = route(App(), text)
    assert (out.intent == "IRRELEVANT") == irrelevant, out
    if irrelevant: assert out.clarification_question
