import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from site_monitor.agents.factory import ROOT

SANDBOX_DIR = ROOT / "sandbox"
# kind → (Dockerfile, files whose content decides when the image is rebuilt)
IMAGES = {"parse": ("parse.Dockerfile", ("parse.Dockerfile", "harness.py")), "browser": ("browser.Dockerfile", ("browser.Dockerfile", "browser.py"))}


class SandboxError(Exception): pass
class SandboxTimeout(SandboxError): pass


def find_runtime(preference: str = "auto") -> str | None:
    order = ["podman", "docker"] if preference == "auto" else [preference]
    return next((r for r in order if shutil.which(r)), None)


# Runs parser code in the no-network parse image and browser jobs in the browser image.
# Every container is thrown away after one job and limited in memory, CPU, processes and time.
class Sandbox:
    def __init__(self, settings, runtime: str | None = None):
        self.cfg, self.scraping = settings.sandbox, settings.scraping
        self.runtime = runtime or find_runtime(self.cfg.runtime)
        if not self.runtime: raise SandboxError("no container runtime found; install podman or docker (settings: sandbox.runtime)")
        self._ready: set[str] = set()
        self._site_locks: dict[str, asyncio.Lock] = {}

    # ---- images ----

    def image(self, kind: str) -> str: return self.cfg.parse_image if kind == "parse" else self.cfg.browser_image

    @staticmethod
    def image_hash(kind: str) -> str:
        h = hashlib.sha256()
        for name in IMAGES[kind][1]: h.update((SANDBOX_DIR / name).read_bytes())
        return h.hexdigest()[:16]

    # build on first use, and again whenever the Dockerfile or script changed (the hash is stored as an image label)
    def ensure_image(self, kind: str) -> None:
        if kind in self._ready: return
        want = self.image_hash(kind)
        got = subprocess.run([self.runtime, "image", "inspect", "--format", '{{ index .Config.Labels "site-monitor.hash" }}', self.image(kind)], capture_output=True, text=True)
        if got.returncode != 0 or got.stdout.strip() != want:
            print(f"[sandbox] building {self.image(kind)} image (first time can take several minutes)...", file=sys.stderr, flush=True)
            r = subprocess.run([self.runtime, "build", "-f", str(SANDBOX_DIR / IMAGES[kind][0]), "-t", self.image(kind), "--label", f"site-monitor.hash={want}", str(SANDBOX_DIR)],
                               capture_output=True, text=True)
            if r.returncode != 0: raise SandboxError(f"building {self.image(kind)} failed:\n{(r.stderr or r.stdout)[-3000:]}")
        self._ready.add(kind)

    # ---- running ----

    async def _run(self, args: list[str], job: dict, timeout: float) -> dict:
        name = f"site-monitor-{uuid.uuid4().hex[:12]}"
        proc = await asyncio.create_subprocess_exec(self.runtime, "run", "--rm", "-i", "--name", name, *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        try: out, err = await asyncio.wait_for(proc.communicate(json.dumps(job).encode()), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            await (await asyncio.create_subprocess_exec(self.runtime, "kill", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)).wait()
            proc.kill()
            await proc.wait()
            raise SandboxTimeout(f"sandbox job took longer than {timeout:.0f}s and was stopped")
        try: return json.loads(out)
        except ValueError:
            killed = " (killed: likely out of memory)" if proc.returncode in (137, -9) else ""
            raise SandboxError(f"sandbox exited {proc.returncode}{killed}: {err.decode(errors='replace')[-2000:] or out.decode(errors='replace')[-500:]}")

    def _limits(self, memory_mb: int, pids: int) -> list[str]:
        return ["--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m", "--cpus", str(self.cfg.cpus), "--pids-limit", str(pids),
                "--security-opt", "no-new-privileges"]

    # mode "start": {"ok", "requests"}; mode "parse": {"ok", "results": [one per page]}
    async def parse_job(self, code: str, mode: str, params: dict, pages: list[dict] | None = None) -> dict:
        await asyncio.to_thread(self.ensure_image, "parse")
        args = ["--network", "none", "--read-only", "--tmpfs", "/tmp:rw,size=64m", "--cap-drop", "ALL", *self._limits(self.cfg.memory_mb, self.cfg.pids_limit), self.image("parse")]
        return await self._run(args, {"code": code, "mode": mode, "params": params, "pages": pages or []}, self.cfg.timeout_seconds)

    # one browser at a time per site profile (Chrome refuses to share a profile)
    async def browser_job(self, job: dict, site_id: str) -> dict:
        await asyncio.to_thread(self.ensure_image, "browser")
        job = {"engine": self.cfg.browser_engine, "channel": self.cfg.browser_channel, "proxy": self.scraping.proxy, "timeout_s": self.scraping.request_timeout_seconds * 2, **job}
        host_alias = ["--add-host", "host.docker.internal:host-gateway"] if Path(self.runtime).name == "docker" else []  # podman provides host.containers.internal
        args = ["-v", f"site-monitor-profile-{site_id}:/profile", *host_alias, *self._limits(self.cfg.browser_memory_mb, self.cfg.browser_pids_limit), self.image("browser")]
        async with self._site_locks.setdefault(site_id, asyncio.Lock()):
            return await self._run(args, job, self.cfg.browser_timeout_seconds)

    # allow_private / allow_hosts are for tests against local servers only
    async def discover(self, url: str, site_id: str, actions: list[dict] | None = None, screenshot: bool = False, engine: str | None = None, allow_private: bool = False,
                       allow_hosts: list[str] = (), screenshot_scale: float = 1.0) -> dict:
        job = {"command": "discover", "url": url, "actions": actions or [], "screenshot": screenshot, "screenshot_scale": screenshot_scale, "allow_private": allow_private,
               "allow_hosts": list(allow_hosts)}
        return await self.browser_job({**job, **({"engine": engine} if engine else {})}, site_id)

    async def browser_fetch(self, requests: list[dict], site_id: str, engine: str | None = None, allow_private: bool = False) -> list[dict]:
        job = {"command": "fetch", "requests": requests, "allow_private": allow_private, **({"engine": engine} if engine else {})}
        out = await self.browser_job(job, site_id)
        if not out.get("ok"): raise SandboxError(out.get("error", "browser fetch failed"))
        return out["pages"]


# Tests only: runs the same harness in a plain local subprocess, with NO isolation. Never use it for real parser code.
class LocalParseRunner:
    async def parse_job(self, code: str, mode: str, params: dict, pages: list[dict] | None = None) -> dict:
        proc = await asyncio.create_subprocess_exec(sys.executable, "-I", str(SANDBOX_DIR / "harness.py"), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate(json.dumps({"code": code, "mode": mode, "params": params, "pages": pages or []}).encode())
        try: return json.loads(out)
        except ValueError: raise SandboxError(f"harness failed: {err.decode()[-2000:]}")
