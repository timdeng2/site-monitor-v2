import json
from types import SimpleNamespace

from site_monitor.guardrails import classify_status
from site_monitor.scraper import FetchResult

# shared fakes for offline tests: the Anthropic client and a website


# fake Anthropic client: parse(), create() and stream() pop scripted responses in order; a scripted exception is raised.
# Each call's arguments are recorded as a JSON copy, so later turns can't change what an earlier call sent.
class FakeClient:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
        self.messages = SimpleNamespace(parse=self._call, create=self._call, stream=self._stream)

    def _call(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, default=str)))
        r = self.responses.pop(0)
        if isinstance(r, Exception): raise r
        return r

    def _stream(self, **kw):
        resp = self._call(**kw)
        class S:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def get_final_message(s): return resp
        return S()


USAGE = SimpleNamespace(input_tokens=10, output_tokens=5)
def reply(out=None, stop="end_turn"): return SimpleNamespace(stop_reason=stop, parsed_output=out, usage=USAGE, stop_details=None)  # a parse() reply


# fake website: {url: html str | json object | HTTP status int}; `seen` collects requested URLs
def site(pages: dict, seen: list | None = None):
    async def fetch(reqs):
        out = []
        for r in reqs:
            if seen is not None: seen.append(r.url)
            body = pages.get(r.url, 404)
            if isinstance(body, int): out.append(FetchResult(r, error_type=classify_status(body), error=f"HTTP {body}")); continue
            text = body if isinstance(body, str) else json.dumps(body)
            out.append(FetchResult(r, page={"url": r.url, "final_url": r.url, "status": 200, "headers": {"content-type": "text/html" if isinstance(body, str) else "application/json"},
                                            "text": text, "json": None if isinstance(body, str) else body, "meta": r.meta, "request": r.model_dump(mode="json"), "json_calls": []}))
        return out
    return fetch
