"""Picks the test files that the changes in this checkout can affect: `.venv/bin/python -m tests.affected`.

tests/record.py keeps a test map: for each test file, the functions that ran, the files it read and the folders it
listed, at one commit. A test file is affected when the checkout differs from that commit in something the map says
it used. `pytest --affected` runs only those (tests/conftest.py); this file run by itself prints them with the
reason for each.

What counts as a change to a Python file is decided on its syntax tree, so moving code or editing a comment changes
nothing, and a change inside one function affects only the test files that ran that function:

- A function changes when its own code does: its header and body, with the bodies of functions defined inside it
  left out. Those are functions of their own.
- Code outside every function belongs to the module, and a class body counts as the code around the class. Where
  a change to it only gives names another value, by assignments, imports and class statements, the names are
  followed to the functions and the module code that mention them, in any file, and the test files that ran or
  loaded those are affected. So is the quickest test file that loads the changed file, which shows that it still
  imports. Any other change to module code affects every test file that loaded the file.
- A class is followed by its name because code reaches a class and its instances only through code that names the
  class. A class that something else can keep hold of, through a decorator other than `dataclass` or a keyword such
  as `metaclass`, counts as any other change.
- A new function affects nothing by its name alone when nothing else can pick it up: a plain function at the top of
  a module, or a plain method of a class with no base class and no decorator other than `dataclass`. Any other new
  or renamed function changes the code around it, because a decorator runs there or reads the class's methods, and
  a method can replace an inherited one.

Following names reads the code and misses what only happens when it runs: a base class that keeps its subclasses
(`__init_subclass__`, `__subclasses__()`, an inherited metaclass), an import that matters for what it loads rather
than for the name it sets, and a name reached without being spelled, through `getattr` with a computed name or
another file's star import. docs/TECH.md lists these limits. The daily run of every test file catches them.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest

MAP_NAME = "cockpit-test-map.json"
MODULE = "<module>"
# A change to one of these can alter any test: they decide what is installed and how pytest runs.
EVERYTHING = ("pyproject.toml", "uv.lock")
# The browser checks run page code in Node, Bun or Chromium, which the recorder does not see read these files.
BROWSER_CODE = ("src/cockpit/static/", "tests/browser/")
BROWSER_CHECKS = "tests/test_browser_checks.py"
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
# A string the interpreter may resolve to names: a dotted path, as getattr and a patch take, or a quoted type.
REFERENCE = re.compile(r"\s*[A-Za-z_][\w.]*(?:\s*[\[\],|][\[\],|\s]*[A-Za-z_][\w.]*)*[\]\s]*")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
STAR_IMPORT = re.compile(r"import\s*\*")
# Git hooks, `git bisect run` and `git rebase --exec` export GIT_DIR (and hooks GIT_INDEX_FILE), which outrank
# `git -C`: under them a git command acts on the checkout that started the run instead of the one it names.
GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


@dataclass(frozen=True)
class Change:
    """One file that differs from the recorded commit. `old` and `new` hold a Python file's text, None for a
    side where the file is absent; for other files they are "" where the file is present."""

    path: str
    old: str | None
    new: str | None


def _git(root: Path, *words: str, check: bool) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name not in GIT_REDIRECTS}
    return subprocess.run(["git", "-C", str(root), *words], check=check, capture_output=True, text=True, env=env)


def git(root: Path, *words: str) -> str:
    return _git(root, *words, check=True).stdout


def map_path(root: Path) -> Path:
    """The map sits in the main repository's git folder: every worktree finds it there and it is never committed."""
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()) / MAP_NAME


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith("tests/") and name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def collected(path: str) -> bool:
    """Whether pytest takes tests, fixtures and hooks out of the file, which it does by going through every name in
    it: no mention in the code shows which names matter there."""
    return is_test_file(path) or PurePosixPath(path).name == "conftest.py"


def _own_code(
    node: ast.AST, prefix: str, in_function: bool, owner: ast.ClassDef | None, found: dict[str, list[ast.AST]]
) -> None:
    """File each function under `node` in `found` by qualified name, and leave in the tree only what belongs to the
    code around it."""
    for _, value in ast.iter_fields(node):
        if not isinstance(value, list):
            continue
        kept = []
        for child in value:
            if isinstance(child, FUNCTION):
                name = prefix + child.name
                _own_code(child, name + ".<locals>.", True, None, found)
                found.setdefault(name, []).append(child)
                decorated = bool(child.decorator_list)
                plain_method = (
                    owner is not None
                    and not owner.bases
                    and not owner.keywords
                    and all(map(_dataclass, owner.decorator_list))
                )
                hook = child.name.startswith("__") and child.name.endswith("__")
                if not in_function and not decorated and (owner is None or (plain_method and not hook)):
                    continue
                header = [*child.decorator_list, child.args, child.returns] if decorated else []
                kept.append(ast.Constant([type(child).__name__, child.name, *header]))
            elif isinstance(child, ast.ClassDef):
                _own_code(child, f"{prefix}{child.name}.", in_function, child, found)
                kept.append(child)
            else:
                if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                    _own_code(child, prefix, in_function, owner, found)
                kept.append(child)
        value[:] = kept


def parts(source: str) -> tuple[dict[str, list[ast.AST]], ast.Module]:
    """Each function's own code by qualified name, and the module with only its own code left in it. A name
    defined more than once, such as a property and its setter, keeps each definition in order."""
    tree = ast.parse(source)
    found: dict[str, list[ast.AST]] = {}
    _own_code(tree, "", False, None, found)
    return found, tree


def scopes(source: str) -> dict[str, list[str]]:
    """The parts of a file as text that two versions compare by, the module's own code under "<module>"."""
    functions, module = parts(source)
    return {name: [ast.dump(node) for node in nodes] for name, nodes in functions.items()} | {MODULE: [ast.dump(module)]}


def changed_names(old: str | None, new: str | None, conftest: bool) -> set[str]:
    """The recorded names in a Python file that a change touches: "<module>" stands for every test file that
    loaded it. `conftest` says the file is a conftest.py, where pytest takes a function by its name alone: one that
    appears there, such as a hook, can change every test below it."""
    if old is None:
        return set()
    if new is None:
        return {MODULE}
    try:
        before, after = scopes(old), scopes(new)
    except SyntaxError:
        return {MODULE}
    changed = {name for name, code in before.items() if after.get(name) != code}
    return changed | {MODULE} if conftest and after.keys() - before.keys() else changed


def same_code(old: str, new: str) -> bool:
    """Whether two versions of a Python file hold the same code in the same order, comments and layout aside."""
    try:
        return ast.dump(ast.parse(old)) == ast.dump(ast.parse(new))
    except SyntaxError:
        return False


@dataclass(frozen=True)
class Words:
    """The names a piece of code mentions, by the way it mentions them: `bare` as a name by itself, `dotted` after
    a dot, `text` inside a string that reads as a reference, and `imported` as (module's last part, name) for each
    name a `from` import takes."""

    bare: frozenset[str]
    dotted: frozenset[str]
    text: frozenset[str]
    imported: frozenset[tuple[str, str]]


def words(nodes: Iterable[ast.AST]) -> Words:
    bare, dotted, text, imported = set(), set(), set(), set()
    for top in nodes:
        for node in ast.walk(top):
            if isinstance(node, ast.Name):
                bare.add(node.id)
            elif isinstance(node, ast.Attribute):
                dotted.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                imported.update(((node.module or "").rpartition(".")[2], alias.name) for alias in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and REFERENCE.fullmatch(node.value):
                text.update(IDENTIFIER.findall(node.value))
    return Words(frozenset(bare), frozenset(dotted), frozenset(text), frozenset(imported))


@dataclass(frozen=True)
class Statement:
    """One statement of a module's own code, an import split into one per name. `binds` holds the names it sets
    when setting names is all it does, and is None for any other statement."""

    code: str
    binds: frozenset[str] | None
    words: Words


def _plain_targets(targets: list[ast.expr]) -> frozenset[str] | None:
    """The names an assignment sets, None when it also sets an attribute or an item."""
    names = set()
    pending = list(targets)
    while pending:
        target = pending.pop()
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            pending.extend(target.elts)
        elif isinstance(target, ast.Starred):
            pending.append(target.value)
        else:
            return None
    return frozenset(names)


# Calls that only build the value they return, read by name.
BUILDERS = frozenset({
    "bytes", "dict", "frozenset", "list", "range", "set", "str", "tuple",
    "logging.getLogger", "Path", "re.compile", "threading.Lock", "timedelta",
})  # fmt: skip


def _only_builds(node: ast.AST) -> bool:
    """Whether every call in a statement only builds a value. Any other call can change more than the names the
    statement sets, as `seen = REGISTRY.setdefault(key, [])` changes REGISTRY."""
    return all(ast.unparse(inner.func) in BUILDERS for inner in ast.walk(node) if isinstance(inner, ast.Call))


def _dataclass(decorator: ast.expr) -> bool:
    """Whether a class decorator is `dataclass`, which hands the class back and keeps it nowhere else."""
    called = decorator.func if isinstance(decorator, ast.Call) else decorator
    return ast.unparse(called).rpartition(".")[2] == "dataclass"


def statements(module: ast.Module) -> list[Statement]:
    """The statements of a module that `parts` left only its own code in."""
    found = []
    for position, node in enumerate(module.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            # `from __future__` changes how the whole file is read, and `*` sets names this file does not show.
            opaque = isinstance(node, ast.ImportFrom) and node.module == "__future__"
            for alias in node.names:
                single = ast.Import([alias]) if isinstance(node, ast.Import) else ast.ImportFrom(node.module, [alias], node.level)
                name = alias.asname or alias.name.partition(".")[0]
                found.append(Statement(ast.dump(single), None if opaque or name == "*" else frozenset({name}), words([single])))
            continue
        binds = None
        mentioned = [node]
        if position == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            binds, mentioned = frozenset({"__doc__"}), []
        elif not any(isinstance(inner, (ast.NamedExpr, ast.Global)) for inner in ast.walk(node)):
            if isinstance(node, ast.Assign) and _only_builds(node):
                binds = _plain_targets(node.targets)
            elif isinstance(node, ast.AnnAssign) and _only_builds(node):
                binds = _plain_targets([node.target])
            elif isinstance(node, ast.ClassDef) and not node.keywords and all(map(_dataclass, node.decorator_list)):
                binds = frozenset({node.name})
        found.append(Statement(ast.dump(node), binds, words(mentioned)))
    return found


def _bound(functions: dict[str, list[ast.AST]], module: ast.Module) -> set[str]:
    """Every name the module may already hold, read generously: only a name outside this set is new to it."""
    names = {"__doc__"} | {name for name in functions if "." not in name}
    for node in ast.walk(module):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.partition(".")[0])
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
    for nodes in functions.values():
        for top in nodes:
            names.update(name for node in ast.walk(top) if isinstance(node, ast.Global) for name in node.names)
    return names


def changed_bindings(old: str, new: str) -> dict[str, bool] | None:
    """The names that a change to a module's own code gives another value, each with whether the name is new to
    the module. None when the change does anything else, or when the order of the code changes with it."""
    try:
        (functions, module), (_, module_now) = parts(old), parts(new)
    except SyntaxError:
        return None
    before, after = statements(module), statements(module_now)
    counts_before, counts_after = Counter(one.code for one in before), Counter(one.code for one in after)
    differing = set(counts_before - counts_after) | set(counts_after - counts_before)
    changed = [one for one in before + after if one.code in differing]
    kept_before = [one.code for one in before if one.code not in differing]
    kept_after = [one.code for one in after if one.code not in differing]
    # A star import can already hold any name, so none can be called new beside one.
    star = any(name == "*" for one in before + after for _, name in one.words.imported)
    if star or kept_before != kept_after or any(one.binds is None for one in changed):
        return None
    known = _bound(functions, module)
    return {name: name not in known for one in changed for name in one.binds}


def module_names(path: str) -> set[str]:
    """The last part of each dotted name a `from` import can reach the file by; "" is a package named by dots alone."""
    file = PurePosixPath(path)
    return {file.parent.name, ""} if file.name == "__init__.py" else {file.stem}


def _mentions(found: Words, name: str, new: bool, own: bool, modules: set[str]) -> bool:
    """Whether code with these words can use `name` of the file that `modules` names; `own` says the code is in
    that file. A name new to its file has no user outside it yet."""
    if own and (name in found.bare or name in found.text):
        return True
    if any((module, "*") in found.imported for module in modules):
        return True
    return not new and (
        name in found.dotted or name in found.text or any((module, name) in found.imported for module in modules)
    )


@dataclass(frozen=True)
class Reach:
    """Where the names of a change are used, each file with the name that led there: `functions` holds the
    functions that mention one, `whole` the files whose module code depends on one, and `bound` the files whose
    module code only hands one on under a name of its own."""

    functions: dict[str, dict[str, str]]
    whole: dict[str, str]
    bound: dict[str, str]


def reach(path: str, seeds: dict[str, bool], files: list[str], read: Callable[[str], str]) -> Reach:
    """Follow the names in `seeds`, which the file at `path` gives another value, through `files`. `seeds` says
    for each name whether it is new to its file, and `read` gives a file's text."""
    known = {(path, name): new for name, new in seeds.items()}
    pending = sorted(known)
    texts: dict[str, str] = {}
    parsed: dict[str, tuple[dict[str, Words], list[Statement]] | None] = {}
    functions: dict[str, dict[str, str]] = {}
    whole: dict[str, str] = {}
    bound: dict[str, str] = {}
    while pending:
        origin, name = pending.pop()
        new = known[origin, name]
        modules = module_names(origin)
        for file in files:
            own = file == origin
            if new and not own:
                continue
            if file not in texts:
                texts[file] = read(file)
            if name not in texts[file] and not STAR_IMPORT.search(texts[file]):
                continue
            if file not in parsed:
                try:
                    found, module = parts(texts[file])
                except SyntaxError:
                    parsed[file] = None
                else:
                    parsed[file] = {function: words(nodes) for function, nodes in found.items()}, statements(module)
            if parsed[file] is None:
                whole.setdefault(file, name)
                continue
            by_function, module_code = parsed[file]
            for function, mentioned in by_function.items():
                if _mentions(mentioned, name, new, own, modules):
                    functions.setdefault(file, {}).setdefault(function, name)
            for statement in module_code:
                if not _mentions(statement.words, name, new, own, modules):
                    continue
                if statement.binds is None or collected(file):
                    whole.setdefault(file, name)
                    continue
                bound.setdefault(file, name)
                for other in sorted(statement.binds):
                    if (file, other) not in known:
                        known[file, other] = False
                        pending.append((file, other))
    return Reach(functions, whole, bound)


def reader(root: Path) -> Callable[[str], str]:
    return lambda path: (root / path).read_text(encoding="utf-8")


def _use(path: str, reached: Reach, run: dict[str, list[str]]) -> str | None:
    """Why a test file that ran `run` depends on a name followed from `path`, None when it does not."""
    for file, functions in reached.functions.items():
        ran = sorted(functions.keys() & set(run.get(file, ())))
        if ran:
            return f"{path}: {functions[ran[0]]}, used in {file}: {ran[0]}"
    for file, name in reached.whole.items():
        if MODULE in run.get(file, ()):
            return f"{path}: {name}, used outside the functions of {file}"
    return None


def _quickest(tests: dict[str, dict], candidates: Iterable[str], files: set[str]) -> str | None:
    """The test file that takes the least time among the `candidates` that loaded every one of `files`."""
    loaders = [
        (tests[test]["seconds"], test)
        for test in candidates
        if test in tests and all(MODULE in tests[test]["run"].get(file, ()) for file in files)
    ]
    return min(loaders)[1] if loaders else None


def folders(paths: set[str]) -> set[str]:
    """Every folder that holds one of `paths`, at any depth; "." is the repository itself."""
    return {parent.as_posix() for path in paths for parent in PurePosixPath(path).parents}


def changes(root: Path, commit: str) -> tuple[list[Change], set[str], set[str]]:
    """What differs between `commit` and the checkout at `root`, and the files of each side."""
    before = set(git(root, "ls-tree", "-r", "--name-only", "-z", commit).split("\0")) - {""}
    tracked = set(git(root, "ls-files", "-z").split("\0")) - {""}
    untracked = set(git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")) - {""}
    now = {path for path in tracked | untracked if (root / path).is_file()}
    differing = set(git(root, "diff", "--name-only", "--no-renames", "-z", commit, "--").split("\0")) - {""}
    found = []
    for path in sorted(differing | untracked):
        python = path.endswith(".py")
        old = (git(root, "show", f"{commit}:{path}") if python else "") if path in before else None
        new = ((root / path).read_text(encoding="utf-8") if python else "") if path in now else None
        if old is not None or new is not None:
            found.append(Change(path, old, new))
    return found, before, now


def select(
    tests: dict[str, dict], differing: list[Change], before: set[str], now: set[str], read: Callable[[str], str]
) -> tuple[dict[str, list[str]], list[str]]:
    """The affected test files, each with its reasons, and the changed files that affect none.

    `tests` is the map's entry per test file; `before` and `now` are the files at the recorded commit and in the
    checkout; `read` gives the checkout's text of a file.
    """
    current = sorted(path for path in now if is_test_file(path))
    chosen: dict[str, list[str]] = {test: ["not in the test map"] for test in current if test not in tests}
    folders_before, folders_now = folders(before), folders(now)
    loaded = sorted({file for entry in tests.values() for file in entry["run"] if file.endswith(".py")} & now)
    unaffecting = []
    for change in differing:
        path = change.path
        reasons: dict[str, str] = {}
        if path in EVERYTHING:
            reasons = dict.fromkeys(current, f"{path} changed")
        elif is_test_file(path):
            reasons[path] = "changed"
        elif path.startswith(BROWSER_CODE) and path.endswith((".js", ".cjs")):
            reasons[BROWSER_CHECKS] = f"{path} is code the browser checks run"
        elif PurePosixPath(path).name == "conftest.py" and change.old is None:
            # pytest finds a conftest by checking that it exists, which the recorder does not see.
            folder = PurePosixPath(path).parent
            reasons = {test: f"{path} appeared" for test in current if folder in PurePosixPath(test).parents}
        python = path.endswith(".py")
        names = changed_names(change.old, change.new, PurePosixPath(path).name == "conftest.py") if python else set()
        reached = None
        if MODULE in names and change.new is not None and not collected(path):
            seeds = changed_bindings(change.old, change.new)
            if seeds is not None:
                names.discard(MODULE)
                reached = reach(path, seeds, loaded, read)
        listed = set()
        if change.old is None or change.new is None:
            # A file that appears or goes changes what a listing of its folder returns, and so does each folder
            # that appears or goes with it.
            appeared = change.old is None
            with_it, without_it = (folders_now, folders_before) if appeared else (folders_before, folders_now)
            for parent in PurePosixPath(path).parents:
                listed.add(parent.as_posix())
                if parent.as_posix() in without_it or parent.as_posix() not in with_it:
                    break
        for test, entry in tests.items():
            ran = names.intersection(entry["run"].get(path, ()))
            if MODULE in ran:
                reasons.setdefault(test, f"{path} changed outside its functions")
            elif ran:
                reasons.setdefault(test, f"{path}: {', '.join(sorted(ran))}")
            if reached is not None and MODULE in entry["run"].get(path, ()):
                use = _use(path, reached, entry["run"])
                if use is not None:
                    reasons.setdefault(test, use)
            if path in entry["read"]:
                reasons.setdefault(test, f"reads {path}")
            for folder in sorted(listed.intersection(entry["listed"])):
                reasons.setdefault(test, f"lists {folder}, where {path} {'appeared' if change.old is None else 'went'}")
        if python and change.old is not None and change.new is not None and not same_code(change.old, change.new):
            # What ran and which names are used do not say whether the file still loads, nor whether a file that
            # takes one of its values into a name of its own while it loads still does. A test file that loads them
            # shows that, so one runs where none was picked: a function moved below the code that calls it while
            # the file loads, or code that only fails to compile, breaks every test and changes nothing recorded.
            for file in [*sorted(reached.bound.keys() - {path} if reached is not None else ()), path]:
                if _quickest(tests, now.intersection(reasons), {path, file}) is not None:
                    continue
                quickest = _quickest(tests, now, {path, file})
                if quickest is not None and file == path:
                    reasons[quickest] = f"{path} changed; the quickest test file that loads it"
                elif quickest is not None:
                    reasons[quickest] = f"{path}: {reached.bound[file]}, kept under a name in {file}; the quickest test file that loads both"
        if not reasons:
            unaffecting.append(path)
        for test, reason in reasons.items():
            if test in now:
                chosen.setdefault(test, []).append(reason)
    return chosen, unaffecting


def recorded(root: Path) -> tuple[dict | None, str]:
    """The test map, or None and why the repository at `root` has none it can use."""
    where = map_path(root)
    if not where.exists():
        return None, f"no test map at {where}"
    found = json.loads(where.read_text(encoding="utf-8"))
    known = _git(root, "cat-file", "-e", f"{found['commit']}^{{commit}}", check=False)
    if known.returncode:
        return None, f"the test map is for commit {found['commit'][:8]}, which this repository lacks"
    return found, ""


@dataclass(frozen=True)
class Selection:
    """`chosen` gives each affected test file's reasons, and is None when every test file runs; `notice` says what
    was picked and why; `unaffecting` lists the changed files that affect no test file."""

    chosen: dict[str, list[str]] | None
    unaffecting: list[str]
    notice: str


def affected(root: Path) -> Selection:
    """The selection for the checkout at `root`. Without a usable map every test file runs, and the notice says so."""
    found, why = recorded(root)
    if found is None:
        return Selection(None, [], f"{why}, so every test file runs (tests/record.py records the map)")
    commit = found["commit"]
    differing, before, now = changes(root, commit)
    chosen, unaffecting = select(found["tests"], differing, before, now, reader(root))
    total = sum(1 for path in now if is_test_file(path))
    notice = f"{len(chosen)} of {total} test files can be affected by the {len(differing)} files that differ from commit {commit[:8]}"
    behind = int(git(root, "rev-list", "--count", f"HEAD..{commit}").strip())
    if behind:
        notice += f"; this checkout is {behind} commits behind that commit, and merging them in narrows the selection"
    return Selection(chosen, unaffecting, notice)


_SELECTION = pytest.StashKey[Selection]()
SHOWN = 15


def selection(config: pytest.Config) -> Selection | None:
    """This pytest run's selection, None without --affected. A pytest-xdist worker takes the one its controller
    made, so every worker collects the same tests even when files change while the workers start."""
    if not config.getoption("affected"):
        return None
    if _SELECTION not in config.stash:
        worker = hasattr(config, "workerinput")
        config.stash[_SELECTION] = Selection(**config.workerinput["affected"]) if worker else affected(config.rootpath)
    return config.stash[_SELECTION]


# tests/conftest.py imports the hooks below, which is how pytest finds them.


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--affected", action="store_true",
        help="run only the test files that the changes in this checkout can affect; `python -m tests.affected` lists them",
    )


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    picked = selection(node.config)
    if picked is not None:
        node.workerinput["affected"] = dataclasses.asdict(picked)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    picked = selection(config)
    if picked is None or picked.chosen is None or not collection_path.is_relative_to(config.rootpath):
        return None
    path = collection_path.relative_to(config.rootpath).as_posix()
    return True if is_test_file(path) and path not in picked.chosen else None


def _left_nothing(config: pytest.Config, chosen: dict[str, list[str]]) -> bool:
    """Whether the selection is why pytest collected no test: the command names no file, which pytest collects
    whatever the selection holds, and none of the chosen files lies in a folder the command names."""
    named = [(config.invocation_params.dir / word.partition("::")[0]).resolve() for word in config.args]
    return not any(path.is_file() for path in named) and not any(
        (config.rootpath / test).is_relative_to(folder) for test in chosen for folder in named
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    picked = selection(session.config)
    if picked is None or picked.chosen is None or exitstatus != pytest.ExitCode.NO_TESTS_COLLECTED:
        return
    if _left_nothing(session.config, picked.chosen):
        # Nothing to run is the answer when the changes affect no test here. A filter that matches no test of the
        # chosen files stays the mistake it is without --affected.
        session.exitstatus = pytest.ExitCode.OK


def report(picked: Selection, shown: int) -> list[str]:
    """The selection in lines for a person: the notice, then up to `shown` test files with their first reasons."""
    lines = [picked.notice]
    tests = sorted((picked.chosen or {}).items())
    for test, reasons in tests[:shown]:
        more = f" (and {len(reasons) - 2} more reasons)" if len(reasons) > 2 else ""
        lines.append(f"  {test}: {'; '.join(reasons[:2])}{more}")
    if len(tests) > shown:
        lines.append(f"  and {len(tests) - shown} more test files; `python -m tests.affected` lists them all")
    if picked.unaffecting:
        lines.append("  no recorded test uses: " + ", ".join(picked.unaffecting))
    return lines


def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    picked = selection(config)
    if picked is not None and not hasattr(config, "workerinput"):
        terminalreporter.write_sep("-", "affected tests")
        for line in report(picked, SHOWN):
            terminalreporter.write_line(line)


def main() -> None:
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    picked = affected(root)
    print("\n".join(report(picked, len(picked.chosen or {}))))


if __name__ == "__main__":
    main()
