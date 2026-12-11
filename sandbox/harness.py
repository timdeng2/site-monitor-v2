"""Runs generated parser code. Reads one JSON job on stdin, prints one JSON result on stdout.

Job:    {"code": str, "mode": "start" | "parse", "params": {...}, "pages": [page, ...]}
Result: start → {"ok": true, "requests": [...]}
        parse → {"ok": true, "results": [{"items": [...], "follow": [...]} | {"error": str}, ...]}  (one entry per page)
        any failure loading the code → {"ok": false, "error": str}

Runs inside the no-network parse container; also importable for local tests (run_job).
Anything the parser prints goes to stderr so stdout stays pure JSON.
"""
import contextlib
import json
import sys
import traceback
import types


def _short_tb(limit: int = 6) -> str:
    lines = traceback.format_exc().strip().splitlines()
    # keep the frames from the parser itself (filename "<parser>") and the final error line
    return "\n".join(lines[-limit * 2:])[-2000:]


def _load(code: str) -> types.ModuleType:
    mod = types.ModuleType("parser")
    exec(compile(code, "<parser>", "exec"), mod.__dict__)
    for fn in ("start_urls", "parse"):
        if not callable(getattr(mod, fn, None)): raise TypeError(f"parser must define {fn}()")
    return mod


def _check_request(r, where: str):
    if isinstance(r, str): return r
    if isinstance(r, dict) and isinstance(r.get("url"), str): return r
    raise TypeError(f"{where}: each request must be a URL string or an object with a 'url', got {r!r:.200}")


def run_job(job: dict) -> dict:
    try:
        with contextlib.redirect_stdout(sys.stderr): mod = _load(job["code"])
    except Exception:
        return {"ok": False, "error": "could not load parser:\n" + _short_tb()}
    params = job.get("params") or {}
    if job.get("mode") == "start":
        try:
            with contextlib.redirect_stdout(sys.stderr): reqs = list(mod.start_urls(params))
            return {"ok": True, "requests": [_check_request(r, "start_urls") for r in reqs]}
        except Exception:
            return {"ok": False, "error": "start_urls failed:\n" + _short_tb()}
    results = []
    for page in job.get("pages") or []:
        try:
            with contextlib.redirect_stdout(sys.stderr): out = mod.parse(page, params)
            if not isinstance(out, dict): raise TypeError(f"parse must return a dict with 'items' and 'follow', got {type(out).__name__}")
            items, follow = out.get("items", []), out.get("follow", [])
            if not isinstance(items, list) or not isinstance(follow, list): raise TypeError("'items' and 'follow' must be lists")
            results.append({"items": items, "follow": [_check_request(r, "follow") for r in follow]})
        except Exception:
            results.append({"error": f"parse failed on {page.get('url')}:\n" + _short_tb()})
    return {"ok": True, "results": results}


def main() -> None:
    try: job = json.load(sys.stdin)
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"bad job JSON: {e}"}))
        return
    out = run_job(job)
    try: text = json.dumps(out, default=str)
    except Exception as e: text = json.dumps({"ok": False, "error": f"parser output is not JSON-serializable: {e}"})
    sys.stdout.write(text)


if __name__ == "__main__":
    main()
