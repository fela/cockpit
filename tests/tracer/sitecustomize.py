"""Records what a test process runs, reads and lists, for the test map that tests/affected.py picks from.

Python imports a module named sitecustomize when it starts. tests/record.py puts this folder on PYTHONPATH and sets
the two variables read below, so the recorder loads into pytest and into each Python process the tests start. Without
both variables it does nothing.

Each process appends lines of "kind<TAB>first<TAB>second" to its own file in $COCKPIT_TEST_MAP_OUT:

  run      a repository file, and the qualified name of code in it that started ("<module>" for the file itself)
  read     a repository file opened as data
  list     a repository folder whose entries were listed
  program  a repository file named in the command of a process the tests started

This file's own code is left out of "run": it runs in every recorded process and in none of the ordinary ones.
"""

import os
import sys

# Code that reads a whole package to fingerprint it. A test does not depend on each file such code touches.
FINGERPRINTS = {("src/cockpit/app.py", "build_version"), ("src/cockpit/codex_worker.py", "code_stamp")}
# A Python file opened below one of these is being imported, collected or quoted in a report, not read as data.
# FastAPI looks up the line of each route's function on its first request, to name it in an error.
NOT_DATA = ("<frozen importlib._bootstrap", "/_pytest/", "/traceback.py", "/warnings.py", "/fastapi/routing.py")
# A folder listed below one of these is the import system or pytest's collection looking for files to load.
NOT_LISTING = ("<frozen importlib._bootstrap", "/_pytest/")
OUTSIDE = (".venv/", ".git/", "node_modules/", ".pytest_cache/")


def _start() -> None:
    out = os.environ.get("COCKPIT_TEST_MAP_OUT")
    root = os.environ.get("COCKPIT_TEST_MAP_ROOT")
    if not out or not root:
        return
    here = os.path.abspath(__file__)
    tracer = os.path.dirname(here)
    prefix = root.rstrip("/") + "/"
    name = os.path.join(out, f"{os.getpid()}-{os.urandom(4).hex()}.tsv")
    target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    seen: set[tuple[str, str, str]] = set()

    def emit(kind: str, first: str, second: str) -> None:
        key = (kind, first, second)
        if key not in seen:
            seen.add(key)
            os.write(target, f"{kind}\t{first}\t{second}\n".encode("utf-8", "surrogateescape"))

    def relative(path: str) -> str | None:
        """A path inside the recorded repository, relative to it."""
        if not path.startswith(prefix):
            return "." if path == prefix[:-1] else None
        found = path[len(prefix) :]
        if f"{found}/".startswith(OUTSIDE) or "__pycache__/" in f"{found}/":
            return None
        return found

    def named(path: object) -> str | None:
        if not isinstance(path, (str, bytes, os.PathLike)):
            return None
        return relative(os.path.abspath(os.fsdecode(path)))

    monitoring = sys.monitoring
    tool = 3
    monitoring.use_tool_id(tool, "cockpit-test-map")

    def started(code, offset):
        filename = code.co_filename
        found = relative(filename)
        if found is not None and filename != here:
            emit("run", found, code.co_qualname)
        return monitoring.DISABLE

    monitoring.register_callback(tool, monitoring.events.PY_START, started)
    monitoring.set_events(tool, monitoring.events.PY_START)

    def cause() -> tuple[str, list[str]] | None:
        """The repository code an audited call was made for, and the library files between the two.

        None when the call serves a fingerprint, or no Python code made it (the interpreter opening its script).
        """
        try:
            frame = sys._getframe(2)
        except ValueError:
            return None
        between: list[str] = []
        while frame is not None:
            found = relative(frame.f_code.co_filename)
            if found is not None:
                return None if (found, frame.f_code.co_name) in FINGERPRINTS else (found, between)
            between.append(frame.f_code.co_filename)
            frame = frame.f_back
        return "", between

    def below(between: list[str], markers: tuple[str, ...]) -> bool:
        return any(marker in filename for filename in between for marker in markers)

    def audit(event: str, args: tuple) -> None:
        if event == "open":
            found = named(args[0])
            if found is None:
                return
            made = cause()
            if made is None:
                return
            if found.endswith(".py") and (not made[0] or below(made[1], NOT_DATA)):
                return
            emit("read", found, "")
        elif event == "os.listdir" or event == "os.scandir":
            found = named(args[0] if args[0] is not None else ".")
            if found is None:
                return
            made = cause()
            if made is not None and not below(made[1], NOT_LISTING):
                emit("list", found, "")
        elif event == "subprocess.Popen":
            _, command, cwd, env = args
            if isinstance(env, dict) and env.get("COCKPIT_TEST_MAP_OUT", out) == out:
                # A test that builds a child's environment itself, or gives it a PYTHONPATH of its own, still gets
                # that child recorded.
                env["COCKPIT_TEST_MAP_OUT"] = out
                env["COCKPIT_TEST_MAP_ROOT"] = root
                paths = [path for path in env.get("PYTHONPATH", "").split(os.pathsep) if path]
                if tracer not in paths:
                    env["PYTHONPATH"] = os.pathsep.join([tracer, *paths])
            elif isinstance(env, dict):
                # A test of the recorder gives its child a recording of its own, which this file then makes.
                own = relative(here)
                if own is not None:
                    emit("read", own, "")
            words = [command] if isinstance(command, (str, bytes, os.PathLike)) else list(command)
            base = os.fsdecode(cwd) if cwd is not None else os.getcwd()
            last = ""
            for word in words:
                if not isinstance(word, (str, bytes, os.PathLike)):
                    continue
                path = os.path.abspath(os.path.join(base, os.fsdecode(word)))
                if last == "-C" and os.path.isdir(path):
                    # git, make, tar and env work in the folder named after -C: their later words name files there.
                    base = path
                found = relative(path)
                if found is not None and found != "." and os.path.isfile(prefix + found):
                    emit("program", found, "")
                last = os.fsdecode(word)

    sys.addaudithook(audit)


_start()
