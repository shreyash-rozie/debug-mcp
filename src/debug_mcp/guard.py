"""Runs INSIDE the sandboxed probe process (standard library only; never imported by the server).

Usage: python -I -B guard.py <job.json>

Loads the probe, installs the action guard, calls probe(data) and writes <job dir>/result.json.
If an action-taking function is about to run, the whole process ends before its body starts.
"""

import asyncio
import dataclasses
import fnmatch
import inspect
import json
import os
import re
import sys
import threading
import traceback

# Blocked anywhere in a function name, e.g. get_or_create_client
ACTION_VERBS = frozenset(
    "create book rebook confirm reschedule cancel update delete remove send resend charge refund pay transfer "
    "insert upsert save persist submit publish enqueue dispatch purchase offboard onboard unsubscribe "
    "revoke enroll".split()
)
# Often nouns too, so blocked only as the first word: post_booking but not format_post_code
LEADING_VERBS = frozenset(
    "make schedule request end mark assign post put patch write notify email sms call dial hangup checkout "
    "checkin commit archive trigger sync add edit modify register unregister subscribe reset invite waitlist "
    "reserve set drop truncate store upload push".split()
)
# The single point each client library sends through. Catches an action whatever its own name is.
OUTGOING = (
    "httpx._client.Client.send",
    "httpx._client.AsyncClient.send",
    "httpx2._client.Client.send",
    "httpx2._client.AsyncClient.send",
    "requests.sessions.Session.send",
    "aiohttp.client.ClientSession._request",
    "urllib3.connectionpool.HTTPConnectionPool.urlopen",
    "urllib.request.OpenerDirector.open",
    "botocore.client.BaseClient._make_api_call",
    "sqlalchemy.engine.base.Connection.execute",
    "sqlalchemy.orm.session.Session.execute",
    "sqlalchemy.orm.session.Session.commit",
    "sqlalchemy.orm.session.Session.flush",
)
# Methods that say nothing by themselves: judge them by their class name, e.g. CreateClient.run
GENERIC_METHODS = frozenset("run execute invoke handle perform process apply start __call__".split())
CO_OPTIMIZED = 0x1  # set for real functions, not for module or class bodies
BLOCKED_EXIT = 97
DATACLASSES_FILE = dataclasses.dataclass.__code__.co_filename


def words(name):
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    return [w for w in re.split(r"[^A-Za-z0-9]+", name.lower()) if w]


def action_reason(module, qualname, in_project, blocked, safe):
    """Why this function must not run, or None. Pure, so the server's tests can check it directly."""
    full = module + "." + qualname
    if full in OUTGOING:  # checked first: "safe" cannot open these
        return "it is an outgoing call (if it only reads data, stub it and declare the stub)"
    if any(fnmatch.fnmatchcase(full, p) for p in safe):
        return None
    for pattern in blocked:
        if fnmatch.fnmatchcase(full, pattern):
            return "matches blocked pattern " + pattern
    if not in_project:
        return None  # libraries: covered by the network, file and process limits
    parts = [p for p in qualname.split(".") if p != "<locals>"]
    names = parts[-1:]
    if parts[-1] in GENERIC_METHODS and len(parts) > 1:
        names = parts[-2:]
    for name in names:
        parts_of_name = words(name)
        hit = [w for w in parts_of_name if w in ACTION_VERBS]
        hit += [w for w in parts_of_name[:1] if w in LEADING_VERBS]
        if hit:
            return "action word '" + hit[0] + "' in the name"
    return None


def is_dataclass_helper(frame):
    """@dataclass runs a generated __create_fn__ that only defines __init__, __eq__ and so on.

    Its name says "create" but it takes no action. The name alone is not enough: the code must be generated
    and called by Python's own dataclasses module. Whatever the class then calls is still judged.
    """
    code, caller = frame.f_code, frame.f_back
    return (
        code.co_name == "__create_fn__"
        and code.co_filename.startswith("<")
        and caller is not None
        and caller.f_code.co_filename == DATACLASSES_FILE
    )


class Guard:
    def __init__(self, job, finish):
        self.roots = tuple(os.path.realpath(r) + os.sep for r in job["roots"])
        self.blocked, self.safe = job["blocked"], job["safe"]
        self.finish = finish
        self.verdicts = {}
        self.active = False
        self.untouchable = {threading.setprofile.__code__, threading.settrace.__code__}
        for name in ("setprofile_all_threads", "settrace_all_threads"):
            if hasattr(threading, name):
                self.untouchable.add(getattr(threading, name).__code__)

    def verdict(self, frame):
        code = frame.f_code
        if not code.co_flags & CO_OPTIMIZED or is_dataclass_helper(frame):
            return None
        filename = code.co_filename
        if filename.startswith("<"):  # frozen or generated code: judge it by the module that owns it
            filename = frame.f_globals.get("__file__") or "/"
        path = os.path.realpath(filename)
        in_project = path.startswith(self.roots) and not re.search(r"/(site-packages|\.venv|venv)/", path)
        module = str(frame.f_globals.get("__name__", "?"))
        qualname = getattr(code, "co_qualname", code.co_name)
        reason = action_reason(module, qualname, in_project, self.blocked, self.safe)
        return reason and {"function": module + "." + qualname, "reason": reason}

    def profile(self, frame, event, arg):
        if event != "call":
            return
        code = frame.f_code
        if code in self.untouchable and self.active:
            self.stop({"function": code.co_name, "reason": "a probe may not change the action guard"}, frame)
        if code not in self.verdicts:
            self.verdicts[code] = self.verdict(frame)
        if self.verdicts[code]:
            self.stop(self.verdicts[code], frame)

    def stop(self, info, frame):
        chain, caller = [], frame.f_back
        while caller is not None and len(chain) < 6:
            if os.path.realpath(caller.f_code.co_filename) != os.path.realpath(__file__):
                chain.append(
                    "%s:%s in %s"
                    % (os.path.basename(caller.f_code.co_filename), caller.f_lineno, caller.f_code.co_name)
                )
            caller = caller.f_back
        self.finish({"status": "blocked", "blocked": dict(info, called_from=chain)})
        os._exit(BLOCKED_EXIT)  # not an exception: code under test cannot catch it

    def audit(self, event, args):
        if not self.active:
            return
        if event in ("sys.setprofile", "sys.settrace"):
            caller = sys._getframe(1)
            if caller.f_code is not threading.Thread._bootstrap_inner.__code__:
                self.stop({"function": event, "reason": "a probe may not change the action guard"}, caller)
        elif event in ("os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.system", "subprocess.Popen"):
            raise PermissionError("starting programs is not allowed in a probe")

    def install(self):
        sys.addaudithook(self.audit)
        threading.setprofile(self.profile)
        sys.setprofile(self.profile)
        self.active = True


def main():
    job_path = os.path.abspath(sys.argv[1])
    folder = os.path.dirname(job_path)
    with open(job_path) as f:
        job = json.load(f)

    def finish(result):
        tmp = os.path.join(folder, "result.tmp")
        with open(tmp, "w") as f:
            json.dump(result, f, default=repr)
        os.replace(tmp, os.path.join(folder, "result.json"))

    sys.path[:0] = job["import_paths"]
    probe_path = os.path.join(folder, "probe_code.py")
    with open(probe_path) as f:
        source = f.read()
    namespace = {"__name__": "probe_code", "__file__": probe_path}
    Guard(job, finish).install()
    try:
        exec(compile(source, probe_path, "exec"), namespace)
        entry = namespace.get("probe")
        if not callable(entry):
            raise TypeError("the probe must define: def probe(data): ...")
        value = entry(job["data"])
        if inspect.isawaitable(value):

            async def wait():
                return await value

            value = asyncio.run(wait())
        result = {"status": "ok", "result": value}
    except BaseException as e:  # includes SystemExit: report it, do not lose it
        result = {
            "status": "error",
            "exception": type(e).__name__,
            "message": str(e),
            "traceback": "".join(traceback.format_exception(type(e), e, e.__traceback__)[-6:]),
        }
    finish(result)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)  # do not run exit handlers or wait for stray threads


if __name__ == "__main__":
    main()
