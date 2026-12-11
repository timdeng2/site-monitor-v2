from typing import Literal

from pydantic import ConfigDict

from site_monitor.agents.factory import App, LLMTruncated, Strict

Intent = Literal["CREATE_MONITOR", "UPDATE_MONITOR", "DELETE_MONITOR", "CREATE_PARSER", "REVISE_PARSER", "DELETE_PARSER", "RUN_NOW", "ADD_NOTE", "QUERY", "INGEST_DOCUMENT", "DELETE_DOCUMENT", "IRRELEVANT"]

# every key is required in the API schema (optional keys make it too complex to compile); Python defaults still apply
class AllRequired(Strict):
    model_config = ConfigDict(json_schema_extra=lambda s, _: s.update(required=list(s["properties"])))

class Param(Strict):
    name: str
    value: str

class MonitorChanges(AllRequired):
    objective: str = ""
    schedule: str = ""
    enabled: bool | None = None
    url: str = ""

class RouterOutput(AllRequired):
    intent: Intent
    url: str = ""
    objective: str = ""
    schedule: str = ""
    attachments: list[str] = []
    monitor_ref: str = ""
    parser_ref: str = ""
    target_ref: str = ""
    site_ref: str = ""
    document_ref: str = ""
    document_path: str = ""
    changes: MonitorChanges = MonitorChanges()
    request: str = ""
    params: list[Param] = []
    note_text: str = ""
    note_category: Literal["", "caution", "context", "todo"] = ""
    kind: Literal["", "guidance", "reference"] = ""
    question: str = ""
    instructions: str = ""
    missing_fields: list[str] = []
    clarification_question: str = ""
    other_requests: list[str] = []

    @property
    def is_complete(self) -> bool: return self.intent != "IRRELEVANT" and not self.missing_fields

    def params_dict(self) -> dict[str, str]: return {p.name: p.value for p in self.params}


# (required, optional) fields per intent; every other content field must stay empty
FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "CREATE_MONITOR": (("url", "objective"), ("schedule", "attachments", "instructions")),
    "UPDATE_MONITOR": (("monitor_ref",), ("changes", "attachments", "instructions")),
    "DELETE_MONITOR": (("monitor_ref",), ()),
    "CREATE_PARSER": (("url", "objective"), ("attachments", "instructions")),
    "REVISE_PARSER": (("parser_ref", "request"), ("attachments", "instructions")),
    "DELETE_PARSER": (("parser_ref",), ()),
    "RUN_NOW": (("target_ref",), ("params",)),
    "ADD_NOTE": (("target_ref", "note_text"), ("note_category",)),
    "QUERY": (("question",), ("monitor_ref", "parser_ref")),
    "INGEST_DOCUMENT": (("document_path",), ("site_ref", "kind")),
    "DELETE_DOCUMENT": (("document_ref",), ()),
    "IRRELEVANT": ((), ()),
}
CONTENT_FIELDS = tuple(f for f in RouterOutput.model_fields if f not in ("intent", "missing_fields", "clarification_question", "other_requests"))


class RouterError(Exception): pass


def _filled(out: Strict, name: str) -> bool:
    v = getattr(out, name)
    if isinstance(v, MonitorChanges): return v.enabled is not None or any(_filled(v, f) for f in ("objective", "schedule", "url"))
    return bool(v.strip()) if isinstance(v, str) else bool(v)


def validate(out: RouterOutput) -> list[str]:
    errors = []
    if out.missing_fields and not out.clarification_question: errors.append("missing_fields is set, so clarification_question must ask the user for them")
    if any(not r.strip() for r in out.other_requests): errors.append("other_requests must not contain blank entries")
    if out.intent == "IRRELEVANT" and not out.clarification_question: errors.append("IRRELEVANT needs a clarification_question explaining what the tool can do")
    required, optional = FIELDS[out.intent]
    for f in out.missing_fields:
        if f not in required + optional: errors.append(f"missing_fields contains '{f}', which is not a field of {out.intent}")
        elif f not in required and not (out.intent == "UPDATE_MONITOR" and f == "changes"): errors.append(f"'{f}' is optional for {out.intent}; leave it empty instead of listing it in missing_fields")
    for f in required:
        if not _filled(out, f) and f not in out.missing_fields: errors.append(f"{out.intent} requires '{f}': fill it from the request or list it in missing_fields")
    for f in CONTENT_FIELDS:
        if f not in required + optional and _filled(out, f): errors.append(f"'{f}' does not belong to {out.intent}; leave it empty")
    if out.intent == "UPDATE_MONITOR" and not (_filled(out, "changes") or out.attachments or "changes" in out.missing_fields):
        errors.append("UPDATE_MONITOR needs at least one entry in changes or attachments, or 'changes' in missing_fields")
    return errors


# conversation is the user's request, or the whole exchange when answering a clarification_question
def route(app: App, conversation: str | list[dict]) -> RouterOutput:
    agent, retries = app.agent("router"), app.settings.agents.router.max_retries
    messages = [{"role": "user", "content": conversation}] if isinstance(conversation, str) else list(conversation)
    last_error = ""
    for _ in range(retries + 1):
        try: out = agent.parse(messages, RouterOutput)
        except LLMTruncated as e:
            last_error = str(e)
            continue
        if not (errors := validate(out)): return out
        last_error = "; ".join(errors)
        messages = messages + [{"role": "assistant", "content": out.model_dump_json()}, {"role": "user", "content": f"Your output was invalid: {last_error}. Return a corrected intent for my original request."}]
    raise RouterError(f"router gave no valid intent after {retries + 1} attempts: {last_error}")
