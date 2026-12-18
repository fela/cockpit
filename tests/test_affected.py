from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import affected
from tests.affected import MODULE, Change, changed_names, scopes, select

TESTS = Path(__file__).parent
REPOSITORY = TESTS.parent
SECONDS = 60
GIT_CONFIG = {"user.name": "t", "user.email": "t@example.test", "commit.gpgsign": "false"}

# Which names a change touches: the sample module is built from these pieces so a case can move one of them.
HEAD = '''\
import functools

LIMIT = 3
'''
AREA = '''

def area(side):
    # the square of the side
    return side * side
'''
REST = '''

@functools.cache
def volume(side):
    return side**3


class Plain:
    def size(self):
        return 1


class Child(Base):
    def size(self):
        return 2


def outer():
    def inner():
        return 1

    @functools.wraps(inner)
    def wrapped(value=1):
        return value

    return inner() + wrapped()


class Box:
    @property
    def width(self):
        return self._width

    @width.setter
    def width(self, value):
        self._width = value
'''
SOURCE = HEAD + AREA + REST
NEW_FUNCTION = '''

def perimeter(side):
    return 4 * side
'''


def test_scopes_names_each_function_as_its_code_object_does() -> None:
    assert set(scopes(SOURCE)) == {
        MODULE, "area", "volume", "Plain.size", "Child.size", "outer", "outer.<locals>.inner",
        "outer.<locals>.wrapped", "Box.width",
    }


def test_a_property_and_its_setter_are_two_definitions_of_one_name() -> None:
    assert len(scopes(SOURCE)["Box.width"]) == 2


@pytest.mark.parametrize(
    ("new", "names"),
    [
        (SOURCE.replace("side * side", "side + side"), {"area"}),
        (SOURCE.replace("# the square of the side", "# side times side"), set()),
        (SOURCE.replace("\n\ndef area", "\n\n\n\ndef area"), set()),
        (HEAD + REST + AREA, set()),
        (SOURCE + NEW_FUNCTION, set()),
        (SOURCE + "\n\n" + "@functools.cache" + NEW_FUNCTION.lstrip("\n"), {MODULE}),
        (SOURCE.replace("        return 1\n\n\nclass Child", "        return 1\n\n    def depth(self):\n"
                        "        return 0\n\n\nclass Child"), set()),
        (SOURCE.replace("        return 2\n", "        return 2\n\n    def depth(self):\n        return 0\n"),
         {MODULE}),
        (SOURCE.replace("        return 1\n\n\nclass Child", "        return 1\n\n    def __len__(self):\n"
                        "        return 0\n\n\nclass Child"), {MODULE}),
        (SOURCE.replace("return 2", "return 3"), {"Child.size"}),
        (SOURCE.replace("def inner():\n        return 1", "def inner():\n        return 5"), {"outer.<locals>.inner"}),
        (SOURCE.replace("return value\n", "return value + 1\n"), {"outer.<locals>.wrapped"}),
        (SOURCE.replace("wrapped(value=1)", "wrapped(value=2)"), {"outer", "outer.<locals>.wrapped"}),
        (SOURCE.replace("LIMIT = 3", "LIMIT = 4"), {MODULE}),
        (SOURCE.replace("@functools.cache", "@functools.lru_cache"), {MODULE, "volume"}),
        (SOURCE.replace("def area", "def surface"), {"area"}),
        (SOURCE.replace("self._width = value", "self._width = int(value)"), {"Box.width"}),
    ],
    ids=[
        "a body change selects that function only",
        "a comment selects nothing",
        "a blank line selects nothing",
        "a moved function selects nothing",
        "a new plain top-level function selects nothing",
        "a new decorated function selects the module",
        "a new plain method on a class without bases selects nothing",
        "a new plain method on a subclass selects the module",
        "a new special method on a class without bases selects the module",
        "a method body change on a subclass selects that method only",
        "a nested function's change selects the nested function only",
        "a decorated nested function's body change selects it only",
        "a decorated nested function's signature change selects the enclosing function",
        "a module constant selects the module",
        "a changed decorator selects the module and the function",
        "a rename selects the old name",
        "a setter's change selects the property's name",
    ],
)
def test_a_change_selects_the_names_whose_own_code_changed(new: str, names: set[str]) -> None:
    assert changed_names(SOURCE, new, False) == names


@pytest.mark.parametrize(
    ("decorator", "names"),
    [
        ("@dataclass", set()),
        ("@dataclasses.dataclass(frozen=True)", set()),
        ("@register", {MODULE}),
        ("@dataclass\n@register", {MODULE}),
    ],
)
def test_a_new_plain_method_selects_the_module_where_a_class_decorator_can_read_the_methods(
    decorator: str, names: set[str]
) -> None:
    old = SOURCE.replace("class Plain:", f"{decorator}\nclass Plain:")
    new = old.replace("        return 1\n\n\nclass Child", "        return 1\n\n    def depth(self):\n        return 0\n\n\nclass Child")
    assert new != old
    assert changed_names(old, new, False) == names


@pytest.mark.parametrize(
    ("new", "names"),
    [
        (SOURCE + NEW_FUNCTION, {MODULE}),
        (SOURCE.replace("        return 1\n\n\nclass Child", "        return 1\n\n    def depth(self):\n"
                        "        return 0\n\n\nclass Child"), {MODULE}),
        (SOURCE.replace("side * side", "side + side"), {"area"}),
        (HEAD + REST + AREA, set()),
    ],
    ids=[
        "a new plain top-level function, such as a hook, selects the module",
        "a new plain method selects the module",
        "a body change selects that function only",
        "a moved function selects nothing",
    ],
)
def test_a_function_that_appears_in_a_conftest_selects_the_module(new: str, names: set[str]) -> None:
    assert changed_names(SOURCE, new, True) == names


def test_a_syntax_error_selects_the_module() -> None:
    assert changed_names(SOURCE, SOURCE + "\ndef broken(:\n", False) == {MODULE}


def test_a_removed_file_selects_the_module() -> None:
    assert changed_names(SOURCE, None, False) == {MODULE}


def test_an_added_file_selects_nothing_by_its_names() -> None:
    assert changed_names(None, SOURCE, False) == set()


# Which test files a change selects, from a map written by hand.
SHAPES = "def area(side):\n    return side * side\n\n\ndef volume(side):\n    return side**3\n"
TEST_AREA = "def test_area():\n    assert True\n"


def _entry(run: dict[str, list[str]], read: list[str], listed: list[str]) -> dict:
    return {"run": run, "read": read, "listed": listed, "seconds": 1.0}


MAP = {
    "tests/test_area.py": _entry({"tests/test_area.py": [MODULE], "src/shapes.py": [MODULE, "area"]}, [], []),
    "tests/test_volume.py": _entry(
        {"tests/test_volume.py": [MODULE], "src/shapes.py": [MODULE, "volume"]}, ["data/sizes.json"], ["data"]
    ),
}
FILES = {
    "tests/test_area.py", "tests/test_volume.py", "src/shapes.py", "data/sizes.json", "data/old/a.json",
    "docs/notes.md", "pyproject.toml",
}
# For a selection that has no need of any file's text: reading one fails.
NO_TEXT = {}.__getitem__


def test_nothing_differing_selects_nothing() -> None:
    assert select(MAP, [], FILES, FILES, NO_TEXT) == ({}, [])


def test_a_test_file_not_in_the_map_is_selected() -> None:
    new = "tests/test_new.py"
    assert select(MAP, [], FILES, FILES | {new}, NO_TEXT) == ({new: ["not in the test map"]}, [])


def test_a_changed_test_file_is_selected() -> None:
    change = Change("tests/test_area.py", TEST_AREA, TEST_AREA.replace("True", "1"))
    assert select(MAP, [change], FILES, FILES, NO_TEXT) == ({"tests/test_area.py": ["changed"]}, [])


def test_a_removed_test_file_is_not_selected() -> None:
    change = Change("tests/test_area.py", TEST_AREA, None)
    assert select(MAP, [change], FILES, FILES - {"tests/test_area.py"}, NO_TEXT) == ({}, [])


@pytest.mark.parametrize("path", ["pyproject.toml", "uv.lock"])
def test_a_change_to_what_is_installed_or_how_pytest_runs_selects_every_test_file(path: str) -> None:
    chosen, _ = select(MAP, [Change(path, "", "")], FILES | {path}, FILES | {path}, NO_TEXT)
    assert chosen == {"tests/test_area.py": [f"{path} changed"], "tests/test_volume.py": [f"{path} changed"]}


@pytest.mark.parametrize("path", ["src/cockpit/static/app.js", "tests/browser/offline_state.cjs"])
def test_a_changed_script_the_browser_checks_run_selects_them(path: str) -> None:
    checks = "tests/test_browser_checks.py"
    tests = MAP | {checks: _entry({checks: [MODULE]}, [], [])}
    files = FILES | {checks, path}
    chosen, _ = select(tests, [Change(path, "", "x")], files, files, NO_TEXT)
    assert chosen == {checks: [f"{path} is code the browser checks run"]}


def test_a_changed_file_a_test_read_selects_that_test() -> None:
    chosen, _ = select(MAP, [Change("data/sizes.json", "", "")], FILES, FILES, NO_TEXT)
    assert chosen == {"tests/test_volume.py": ["reads data/sizes.json"]}


def test_a_file_appearing_in_a_listed_folder_selects_the_test_that_listed_it() -> None:
    chosen, _ = select(MAP, [Change("data/more.json", None, "")], FILES, FILES | {"data/more.json"}, NO_TEXT)
    assert chosen == {"tests/test_volume.py": ["lists data, where data/more.json appeared"]}


def test_a_file_going_from_a_listed_folder_selects_the_test_that_listed_it() -> None:
    chosen, _ = select(MAP, [Change("data/old/a.json", "", None)], FILES, FILES - {"data/old/a.json"}, NO_TEXT)
    assert chosen == {"tests/test_volume.py": ["lists data, where data/old/a.json went"]}


def test_a_file_appearing_in_a_new_subfolder_changes_the_listing_of_the_folder_above() -> None:
    chosen, _ = select(MAP, [Change("data/new/b.json", None, "")], FILES, FILES | {"data/new/b.json"}, NO_TEXT)
    assert chosen == {"tests/test_volume.py": ["lists data, where data/new/b.json appeared"]}


def test_a_file_appearing_in_an_existing_subfolder_leaves_the_listing_of_the_folder_above() -> None:
    assert select(MAP, [Change("data/old/b.json", None, "")], FILES, FILES | {"data/old/b.json"}, NO_TEXT) == (
        {}, ["data/old/b.json"]
    )


def test_a_changed_function_selects_only_the_tests_that_ran_it() -> None:
    change = Change("src/shapes.py", SHAPES, SHAPES.replace("side * side", "side + side"))
    assert select(MAP, [change], FILES, FILES, NO_TEXT) == ({"tests/test_area.py": ["src/shapes.py: area"]}, [])


def test_a_change_outside_the_functions_selects_every_test_that_loaded_the_file() -> None:
    change = Change("src/shapes.py", SHAPES, "print()\n\n" + SHAPES)
    chosen, _ = select(MAP, [change], FILES, FILES, NO_TEXT)
    assert chosen == {
        "tests/test_area.py": ["src/shapes.py changed outside its functions"],
        "tests/test_volume.py": ["src/shapes.py changed outside its functions"],
    }


def test_changes_no_recorded_test_uses_are_listed_as_affecting_none() -> None:
    files = FILES | {"src/spare.py"}
    differing = [
        Change("docs/notes.md", "", ""),
        Change("src/shapes.py", SHAPES, SHAPES.replace("def volume", "# cubed\ndef volume")),
        Change("src/spare.py", "def cube():\n    pass\n", "def cube():\n    return 1\n"),
    ]
    assert select(MAP, differing, files, files, NO_TEXT) == ({}, ["docs/notes.md", "src/shapes.py", "src/spare.py"])


CUBE = "\n\ndef cube(side):\n    return side**3\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (SHAPES + CUBE, SHAPES + CUBE.replace("side**3", "side * side * side")),
        (SHAPES + CUBE, SHAPES + CUBE.replace("    return", "    break\n    return")),
        (SHAPES + CUBE, CUBE.lstrip("\n") + "\n\n" + SHAPES),
        (SHAPES, SHAPES + CUBE),
    ],
    ids=["a function no test ran", "code that parses and does not compile", "a moved function", "a new function"],
)
def test_changed_code_that_no_selected_test_loads_selects_the_quickest_test_file_that_loads_its_file(
    old: str, new: str
) -> None:
    tests = {**MAP, "tests/test_volume.py": {**MAP["tests/test_volume.py"], "seconds": 0.5}}
    assert select(tests, [Change("src/shapes.py", old, new)], FILES, FILES, NO_TEXT) == (
        {"tests/test_volume.py": ["src/shapes.py changed; the quickest test file that loads it"]}, []
    )


def test_a_new_function_in_a_conftest_selects_every_test_that_loaded_it() -> None:
    conftest = "tests/conftest.py"
    tests = {
        "tests/test_area.py": _entry({conftest: [MODULE]}, [], []),
        "tests/test_volume.py": _entry({conftest: [MODULE]}, [], []),
        "tests/test_elsewhere.py": _entry({"src/shapes.py": [MODULE]}, [], []),
    }
    files = set(tests) | {conftest}
    change = Change(conftest, "import pytest\n", "import pytest\n\n\ndef pytest_runtest_setup(item):\n    pass\n")
    chosen, _ = select(tests, [change], files, files, NO_TEXT)
    reason = [f"{conftest} changed outside its functions"]
    assert chosen == {"tests/test_area.py": reason, "tests/test_volume.py": reason}


def test_a_new_conftest_selects_every_test_file_below_it() -> None:
    new = "tests/conftest.py"
    chosen, _ = select(MAP, [Change(new, None, "")], FILES, FILES | {new}, NO_TEXT)
    assert chosen == {"tests/test_area.py": [f"{new} appeared"], "tests/test_volume.py": [f"{new} appeared"]}


# A change to module code that only gives names another value: the names are followed to the code that uses them.
STORE = "src/store.py"
USER = "src/user.py"
CONSTANT = "LIMIT = 3\n\n\ndef cap(value):\n    return min(value, LIMIT)\n\n\ndef other():\n    return 1\n"
QUICKEST = f"{STORE} changed; the quickest test file that loads it"
OUTSIDE = f"{STORE} changed outside its functions"


def _timed(run: dict[str, list[str]], seconds: float) -> dict:
    return {"run": run, "read": [], "listed": [], "seconds": seconds}


# Three test files that load the store: one runs cap, which uses LIMIT, one runs other, and the quickest runs neither.
LOADERS = {
    "tests/test_cap.py": _timed({STORE: [MODULE, "cap"]}, 3.0),
    "tests/test_other.py": _timed({STORE: [MODULE, "other"]}, 2.0),
    "tests/test_import.py": _timed({STORE: [MODULE]}, 1.0),
}
EVERY_LOADER = {test: [OUTSIDE] for test in LOADERS}


def _follow(tests: dict[str, dict], path: str, old: str, new: str, texts: dict[str, str]) -> dict[str, list[str]]:
    """The test files that a change to `path` selects, `texts` holding the text of every other file it may read."""
    files = set(tests) | set(texts) | {path}
    chosen, _ = select(tests, [Change(path, old, new)], files, files, {**texts, path: new}.__getitem__)
    return chosen


def _with_user(run: list[str]) -> dict[str, dict]:
    """The loaders of the store, and a slower test file that loads src/user.py and runs `run` in it."""
    return {**LOADERS, "tests/test_user.py": _timed({STORE: [MODULE], USER: [MODULE, *run]}, 4.0)}


def test_a_changed_constant_selects_the_tests_that_ran_a_function_using_it() -> None:
    assert _follow(LOADERS, STORE, CONSTANT, CONSTANT.replace("3", "4"), {}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
    }


def test_a_changed_constant_no_test_uses_selects_the_quickest_test_file_that_loads_its_file() -> None:
    assert _follow(LOADERS, STORE, CONSTANT + "\nSPARE = 1\n", CONSTANT + "\nSPARE = 2\n", {}) == {
        "tests/test_import.py": [QUICKEST]
    }


def test_a_constant_is_followed_into_a_function_of_another_file_that_reads_it_as_an_attribute() -> None:
    user = "import store\n\n\ndef limited(value):\n    return min(value, store.LIMIT)\n\n\ndef plain():\n    return 0\n"
    tests = {**LOADERS, "tests/test_user.py": _timed({STORE: [MODULE], USER: [MODULE, "limited"]}, 4.0),
             "tests/test_plain.py": _timed({STORE: [MODULE], USER: [MODULE, "plain"]}, 5.0)}
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_user.py": [f"{STORE}: LIMIT, used in {USER}: limited"],
    }


@pytest.mark.parametrize(
    ("user", "name"),
    [
        ("from store import LIMIT\n\n\ndef limited(value):\n    return min(value, LIMIT)\n", "LIMIT"),
        ("from store import LIMIT as CEILING\n\n\ndef limited(value):\n    return min(value, CEILING)\n", "CEILING"),
    ],
    ids=["by its own name", "by an alias"],
)
def test_an_imported_constant_is_followed_into_the_importing_files_functions(user: str, name: str) -> None:
    tests = {
        **LOADERS,
        "tests/test_user.py": _timed({STORE: [MODULE], USER: [MODULE, "limited"]}, 5.0),
        "tests/test_both.py": _timed({STORE: [MODULE], USER: [MODULE]}, 4.0),
    }
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_user.py": [f"{STORE}: {name}, used in {USER}: limited"],
    }


def test_a_file_that_keeps_a_changed_name_where_no_selected_test_loads_it_selects_the_quickest_loader_of_both() -> None:
    user = "from store import LIMIT\n\n\ndef limited(value):\n    return min(value, LIMIT)\n"
    tests = {
        **LOADERS,
        "tests/test_slow.py": _timed({STORE: [MODULE], USER: [MODULE]}, 5.0),
        "tests/test_both.py": _timed({STORE: [MODULE], USER: [MODULE]}, 4.0),
    }
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_both.py": [f"{STORE}: LIMIT, kept under a name in {USER}; the quickest test file that loads both"],
    }


def test_a_constant_is_followed_through_a_constant_of_its_own_file_computed_from_it() -> None:
    store = CONSTANT + "\n\nDOUBLE = LIMIT * 2\n\n\ndef doubled():\n    return DOUBLE\n"
    tests = {**LOADERS, "tests/test_doubled.py": _timed({STORE: [MODULE, "doubled"]}, 4.0)}
    chosen = _follow(tests, STORE, store, store.replace("LIMIT = 3", "LIMIT = 4"), {})
    assert chosen == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_doubled.py": [f"{STORE}: DOUBLE, used in {STORE}: doubled"],
    }


def test_a_constant_used_by_its_own_files_module_code_other_than_an_assignment_selects_every_loader() -> None:
    store = CONSTANT + "\n\nprint(LIMIT)\n"
    outside = [f"{STORE}: LIMIT, used outside the functions of {STORE}"]
    assert _follow(LOADERS, STORE, store, store.replace("3", "4"), {}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_other.py": outside,
        "tests/test_import.py": outside,
    }


def test_a_changed_assignment_that_only_builds_a_value_is_followed_by_its_name() -> None:
    store = CONSTANT.replace("LIMIT = 3", "import re\n\nLIMIT = re.compile('a+')")
    assert _follow(LOADERS, STORE, store, store.replace("a+", "b+"), {}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
    }


def test_a_changed_assignment_that_calls_more_than_a_builder_selects_every_loader() -> None:
    # The call changes FLAGS, which the name it sets does not show.
    store = CONSTANT + '\nFLAGS = {}\nseen = FLAGS.setdefault("ready", True)\n'
    assert _follow(LOADERS, STORE, store, store.replace("True", "False"), {}) == EVERY_LOADER


def test_a_constant_used_by_an_assignment_that_calls_more_than_a_builder_selects_every_loader() -> None:
    # What register does with LIMIT can reach further than HANDLER, the name that keeps its result.
    store = CONSTANT + "\n\nHANDLER = register(LIMIT)\n"
    outside = [f"{STORE}: LIMIT, used outside the functions of {STORE}"]
    assert _follow(LOADERS, STORE, store, store.replace("3", "4"), {}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_other.py": outside,
        "tests/test_import.py": outside,
    }


def test_a_constant_used_by_an_if_block_of_another_file_selects_every_test_that_loaded_that_file() -> None:
    user = "import store\n\nif store.LIMIT > 2:\n    MODE = 'wide'\n"
    tests = _with_user([])
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_user.py": [f"{STORE}: LIMIT, used outside the functions of {USER}"],
    }


def test_a_file_that_does_not_parse_and_mentions_a_followed_name_selects_every_test_that_loaded_it() -> None:
    user = "import store\n\ndef broken(:\n    return store.LIMIT\n"
    tests = _with_user([])
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user})["tests/test_user.py"] == [
        f"{STORE}: LIMIT, used outside the functions of {USER}"
    ]


ITEM = "from dataclasses import dataclass\n\n\nclass Named:\n    pass\n\n\n@dataclass\nclass Item:\n    name: str\n"
CLASS = ITEM + "\n\ndef make():\n    return Item('a')\n\n\ndef other():\n    return 1\n"
CLASS_LOADERS = {
    "tests/test_make.py": _timed({STORE: [MODULE, "make"]}, 3.0),
    "tests/test_other.py": _timed({STORE: [MODULE, "other"]}, 2.0),
    "tests/test_import.py": _timed({STORE: [MODULE]}, 1.0),
}


@pytest.mark.parametrize(
    "new",
    [
        CLASS.replace("    name: str\n", "    name: str\n    size: int = 0\n"),
        CLASS.replace("class Item:", "class Item(Named):"),
        CLASS.replace("    name: str\n", "    name: str\n\n    def __len__(self):\n        return 0\n"),
    ],
    ids=["a new field", "a new base", "a new special method"],
)
def test_a_changed_class_is_followed_by_its_name_to_the_functions_that_use_it(new: str) -> None:
    assert _follow(CLASS_LOADERS, STORE, CLASS, new, {}) == {
        "tests/test_make.py": [f"{STORE}: Item, used in {STORE}: make"],
    }


@pytest.mark.parametrize(
    "decorator",
    ["@dataclass", "@dataclass(frozen=True)", "@dataclasses.dataclass"],
)
def test_a_dataclass_in_any_spelling_is_followed_by_its_name(decorator: str) -> None:
    store = CLASS.replace("@dataclass", decorator)
    new = store.replace("    name: str\n", "    name: str\n    size: int = 0\n")
    assert _follow(CLASS_LOADERS, STORE, store, new, {}) == {
        "tests/test_make.py": [f"{STORE}: Item, used in {STORE}: make"],
    }


def test_a_subclass_in_another_file_is_followed_by_its_own_name() -> None:
    user = "from store import Item\n\n\nclass Tool(Item):\n    pass\n\n\ndef make_tool():\n    return Tool('t')\n"
    tests = {
        **CLASS_LOADERS,
        "tests/test_tool.py": _timed({STORE: [MODULE], USER: [MODULE, "make_tool"]}, 5.0),
        "tests/test_both.py": _timed({STORE: [MODULE], USER: [MODULE]}, 4.0),
    }
    new = CLASS.replace("    name: str\n", "    name: str\n    size: int = 0\n")
    assert _follow(tests, STORE, CLASS, new, {USER: user}) == {
        "tests/test_make.py": [f"{STORE}: Item, used in {STORE}: make"],
        "tests/test_tool.py": [f"{STORE}: Tool, used in {USER}: make_tool"],
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("import functools\n\n\n" "@functools.total_ordering\nclass Item:\n    name = 'a'\n",
         "import functools\n\n\n" "@functools.total_ordering\nclass Item:\n    name = 'b'\n"),
        ("class Item(metaclass=Meta):\n    name = 'a'\n", "class Item(metaclass=Meta):\n    name = 'b'\n"),
        ("import functools\n\n\n" "@functools.cache\ndef cached(value=1):\n    return value\n",
         "import functools\n\n\n" "@functools.cache\ndef cached(value=2):\n    return value\n"),
        ("if LIMIT:\n    WIDE = 1\n", "if LIMIT:\n    WIDE = 2\n"),
        ("", "from __future__ import annotations\n"),
        ("", "from os import *\n"),
        ("from os import *\n", "from os import *\n\nWIDE = 1\n"),
        ("", "LIMIT += 1\n"),
        ("cap.limit = 1\n", "cap.limit = 2\n"),
        ("TABLE = {}\nTABLE['a'] = 1\n", "TABLE = {}\nTABLE['a'] = 2\n"),
        ("WIDE = (seen := 1)\n", "WIDE = (seen := 2)\n"),
        ("WIDE = 1\nNARROW = 0\nEMPTY = 0\n", "WIDE = 2\nEMPTY = 0\nNARROW = 0\n"),
    ],
    ids=[
        "a class with a decorator other than dataclass",
        "a class with a metaclass",
        "a changed header of a decorated function",
        "a changed if block",
        "a future import",
        "a new star import",
        "a binding beside a star import",
        "an augmented assignment",
        "an assignment to an attribute",
        "an assignment to an item",
        "a walrus",
        "a changed binding beside a reorder of unchanged ones",
    ],
)
def test_any_other_change_to_module_code_selects_every_test_that_loaded_the_file(old: str, new: str) -> None:
    change = Change(STORE, CONSTANT + "\n\n" + old, CONSTANT + "\n\n" + new)
    files = set(LOADERS) | {STORE}
    assert select(LOADERS, [change], files, files, NO_TEXT) == (EVERY_LOADER, [])


def test_a_name_new_to_its_file_is_followed_only_into_that_files_functions() -> None:
    old = CONSTANT + "\n\ndef ceiling():\n    return CEILING\n"
    new = old.replace("LIMIT = 3\n", "LIMIT = 3\nCEILING = 9\n")
    tests = {
        **LOADERS,
        "tests/test_ceiling.py": _timed({STORE: [MODULE, "ceiling"]}, 4.0),
        "tests/test_user.py": _timed({STORE: [MODULE], USER: [MODULE, "ceiling"]}, 5.0),
    }
    user = "import store\n\n\ndef ceiling():\n    return store.CEILING\n"
    assert _follow(tests, STORE, old, new, {USER: user}) == {
        "tests/test_ceiling.py": [f"{STORE}: CEILING, used in {STORE}: ceiling"],
    }


def test_a_new_import_selects_only_the_functions_that_use_it() -> None:
    old = "from os import path\n\n" + CONSTANT + "\n\ndef joined(parts):\n    return separator.join(parts)\n"
    new = old.replace("from os import path\n", "from os import path, sep as separator\n")
    tests = {**LOADERS, "tests/test_joined.py": _timed({STORE: [MODULE, "joined"]}, 4.0)}
    assert _follow(tests, STORE, old, new, {}) == {
        "tests/test_joined.py": [f"{STORE}: separator, used in {STORE}: joined"],
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("from os import path, sep\n", "from os import path\nfrom os import sep\n"),
        ("from os import path\nfrom os import sep\n", "from os import path, sep\n"),
    ],
    ids=["split", "merged"],
)
def test_an_import_line_split_or_merged_without_changing_what_it_imports_selects_only_the_quickest_loader(
    old: str, new: str
) -> None:
    assert _follow(LOADERS, STORE, old + CONSTANT, new + CONSTANT, {}) == {"tests/test_import.py": [QUICKEST]}


def test_a_docstring_change_selects_only_the_quickest_loader() -> None:
    assert _follow(LOADERS, STORE, '"""Old."""\n' + CONSTANT, '"""New."""\n' + CONSTANT, {}) == {
        "tests/test_import.py": [QUICKEST]
    }


def test_a_docstring_change_is_followed_into_code_that_reads_the_modules_doc() -> None:
    user = "import store\n\n\ndef describe():\n    return store.__doc__\n"
    tests = _with_user(["describe"])
    assert _follow(tests, STORE, '"""Old."""\n' + CONSTANT, '"""New."""\n' + CONSTANT, {USER: user}) == {
        "tests/test_user.py": [f"{STORE}: __doc__, used in {USER}: describe"],
    }


@pytest.mark.parametrize(
    ("path", "loader", "text"),
    [
        ("tests/test_limit.py", "tests/test_limit.py", "from store import LIMIT\n\n\ndef test_limit():\n    assert True\n"),
        ("tests/conftest.py", "tests/test_loaded.py", "import store\n\nWIDE = store.LIMIT * 2\n"),
    ],
    ids=["a test file", "a conftest"],
)
def test_a_constant_mentioned_by_the_module_code_of_a_file_pytest_collects_selects_every_test_that_loaded_it(
    path: str, loader: str, text: str
) -> None:
    tests = {**LOADERS, loader: _timed({STORE: [MODULE], path: [MODULE]}, 4.0)}
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {path: text}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        loader: [f"{STORE}: LIMIT, used outside the functions of {path}"],
    }


@pytest.mark.parametrize(
    ("path", "first"),
    [("tests/conftest.py", "tests/conftest.py changed outside its functions"), ("tests/test_a.py", "changed")],
    ids=["a conftest", "a test file"],
)
def test_a_changed_constant_of_a_file_pytest_collects_selects_every_test_that_loaded_it(path: str, first: str) -> None:
    tests = {
        "tests/test_a.py": _timed({path: [MODULE]}, 2.0),
        "tests/test_b.py": _timed({path: [MODULE]}, 1.0),
        "tests/test_c.py": _timed({STORE: [MODULE]}, 1.0),
    }
    files = set(tests) | {path, STORE}
    chosen, _ = select(tests, [Change(path, "LIMIT = 3\n", "LIMIT = 4\n")], files, files, NO_TEXT)
    assert chosen == {"tests/test_a.py": [first], "tests/test_b.py": [f"{path} changed outside its functions"]}


def test_a_star_import_in_another_file_selects_every_test_that_loaded_that_file() -> None:
    user = "from store import *\n\n\ndef plain():\n    return 0\n"
    tests = _with_user(["plain"])
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
        "tests/test_user.py": [f"{STORE}: LIMIT, used outside the functions of {USER}"],
    }


def test_a_removed_name_that_another_file_imports_selects_its_users_or_the_quickest_loader_of_both() -> None:
    old = CONSTANT.replace("LIMIT = 3\n", "LIMIT = 3\nCEILING = 9\n")
    user = "from store import CEILING\n\n\ndef ceiling():\n    return CEILING\n\n\ndef plain():\n    return 0\n"
    tests = {
        **LOADERS,
        "tests/test_plain.py": _timed({STORE: [MODULE], USER: [MODULE, "plain"]}, 6.0),
        "tests/test_both.py": _timed({STORE: [MODULE], USER: [MODULE]}, 4.0),
    }
    # No test ran ceiling, and tests/test_plain.py fails to import src/user.py: the quickest test file that loads
    # both files shows that, and it loads the store too.
    assert _follow(tests, STORE, old, CONSTANT, {USER: user}) == {
        "tests/test_both.py": [f"{STORE}: CEILING, kept under a name in {USER}; the quickest test file that loads both"],
    }
    ran = {**tests, "tests/test_ceiling.py": _timed({STORE: [MODULE], USER: [MODULE, "ceiling"]}, 5.0)}
    assert _follow(ran, STORE, old, CONSTANT, {USER: user}) == {
        "tests/test_ceiling.py": [f"{STORE}: CEILING, used in {USER}: ceiling"],
    }


@pytest.mark.parametrize(
    ("literal", "reasons"),
    [
        ('"store.LIMIT"', [f"{STORE}: LIMIT, used in {USER}: described"]),
        ('"list[LIMIT]"', [f"{STORE}: LIMIT, used in {USER}: described"]),
        ('"the LIMIT is reached"', None),
    ],
    ids=["a dotted path", "a quoted type", "a sentence"],
)
def test_a_string_mentions_a_name_when_it_reads_as_a_reference(literal: str, reasons: list[str] | None) -> None:
    user = f"def described():\n    return {literal}\n"
    chosen = _follow(_with_user(["described"]), STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user})
    assert chosen.get("tests/test_user.py") == reasons


def test_a_name_of_a_package_is_followed_into_a_relative_import_of_it() -> None:
    package, user = "src/pkg/__init__.py", "src/pkg/user.py"
    text = "from . import LIMIT\n\n\ndef limited(value):\n    return min(value, LIMIT)\n"
    tests = {
        "tests/test_user.py": _timed({package: [MODULE], user: [MODULE, "limited"]}, 2.0),
        "tests/test_import.py": _timed({package: [MODULE]}, 1.0),
    }
    assert _follow(tests, package, "LIMIT = 3\n", "LIMIT = 4\n", {user: text}) == {
        "tests/test_user.py": [f"{package}: LIMIT, used in {user}: limited"],
    }


def test_a_name_another_file_sets_for_itself_is_not_followed_there() -> None:
    user = "LIMIT = 7\n\n\ndef own():\n    return LIMIT\n"
    chosen = _follow(_with_user(["own"]), STORE, CONSTANT, CONSTANT.replace("3", "4"), {USER: user})
    assert "tests/test_user.py" not in chosen


def test_a_followed_name_selects_no_test_file_that_did_not_load_the_changed_file() -> None:
    # An attribute of the same name on something else: its users never loaded the store.
    other = "def own(settings):\n    return settings.LIMIT\n"
    tests = {**LOADERS, "tests/test_own.py": _timed({"src/other.py": [MODULE, "own"]}, 0.5)}
    assert _follow(tests, STORE, CONSTANT, CONSTANT.replace("3", "4"), {"src/other.py": other}) == {
        "tests/test_cap.py": [f"{STORE}: LIMIT, used in {STORE}: cap"],
    }


# What differs from the map's commit, in a git repository of the test's own.


def _git(root: Path, *words: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *words], capture_output=True, text=True, timeout=SECONDS, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def _repository(root: Path, files: dict[str, str]) -> str:
    """A git repository at `root` holding `files` in one commit, whose id it returns."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "--template=", "-b", "main")
    for name, value in GIT_CONFIG.items():
        _git(root, "config", name, value)
    _write(root, files)
    return _commit(root, "start")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _write_map(root: Path, commit: str, tests: dict[str, dict]) -> None:
    affected.map_path(root).write_text(json.dumps({"commit": commit, "tests": tests}))


START = {
    ".gitignore": "*.log\n",
    "src/shapes.py": SHAPES,
    "data/sizes.json": "[1]\n",
    "tests/test_area.py": TEST_AREA,
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _repository(root, START)
    return root


def test_changes_holds_committed_uncommitted_untracked_and_deleted_files(repo: Path) -> None:
    start = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, {"src/shapes.py": SHAPES.replace("side * side", "side + side")})
    _commit(repo, "area")
    _write(repo, {"data/sizes.json": "[2]\n", "notes/new.txt": "new\n", "debug.log": "ignored\n"})
    (repo / "tests" / "test_area.py").unlink()
    differing, before, now = affected.changes(repo, start)
    assert differing == [
        Change("data/sizes.json", "", ""),
        Change("notes/new.txt", None, ""),
        Change("src/shapes.py", SHAPES, SHAPES.replace("side * side", "side + side")),
        Change("tests/test_area.py", TEST_AREA, None),
    ]
    assert before == set(START)
    assert now == {".gitignore", "src/shapes.py", "data/sizes.json", "notes/new.txt"}


def test_without_a_map_every_test_file_runs(repo: Path) -> None:
    picked = affected.affected(repo)
    assert picked.chosen is None
    assert picked.notice.startswith(f"no test map at {affected.map_path(repo)}, so every test file runs")


def test_a_map_of_a_commit_the_repository_lacks_runs_every_test_file(repo: Path) -> None:
    _write_map(repo, "0" * 40, {})
    assert affected.recorded(repo) == (None, "the test map is for commit 00000000, which this repository lacks")
    assert affected.affected(repo).chosen is None


def test_a_map_selects_by_what_differs_from_its_commit(repo: Path) -> None:
    start = _git(repo, "rev-parse", "HEAD").strip()
    _write_map(repo, start, {"tests/test_area.py": _entry({"src/shapes.py": ["area"]}, [], [])})
    _write(repo, {"src/shapes.py": SHAPES.replace("side * side", "side + side")})
    assert affected.affected(repo) == affected.Selection(
        {"tests/test_area.py": ["src/shapes.py: area"]}, [],
        f"1 of 1 test files can be affected by the 1 files that differ from commit {start[:8]}",
    )


def test_a_checkout_behind_the_maps_commit_is_told_so(repo: Path) -> None:
    start = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, {"docs/notes.md": "notes\n"})
    later = _commit(repo, "notes")
    _write_map(repo, later, {"tests/test_area.py": _entry({}, [], [])})
    _git(repo, "checkout", "-q", start)
    assert affected.affected(repo).notice == (
        f"0 of 1 test files can be affected by the 1 files that differ from commit {later[:8]}; this checkout is 1 "
        "commits behind that commit, and merging them in narrows the selection"
    )


def test_every_worktree_finds_the_map_in_the_main_repositorys_git_folder(repo: Path, tmp_path: Path) -> None:
    _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "worktree"))
    assert affected.map_path(tmp_path / "worktree") == repo / ".git" / affected.MAP_NAME


def test_git_variables_that_name_another_checkout_stay_out_of_the_selection(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _git(repo, "rev-parse", "HEAD").strip()
    _write_map(repo, start, {"tests/test_area.py": _entry({"src/shapes.py": ["area"]}, [], [])})
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    _write(worktree, {"src/shapes.py": SHAPES.replace("side * side", "side + side")})
    # What a git hook or `git bisect run` of the main checkout hands to a test run it starts in the worktree.
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert affected.affected(worktree).chosen == {"tests/test_area.py": ["src/shapes.py: area"]}


# The recorder, loaded into Python processes started on a sample folder of the test's own.


def _without_recording() -> dict[str, str]:
    """This process's environment without the recorder's variables, which a recording of this file sets."""
    return {name: value for name, value in os.environ.items() if not name.startswith("COCKPIT_TEST_MAP_")}


def _recorder_env(root: Path, out: Path) -> dict[str, str]:
    paths = [str(root / "tests" / "tracer"), *filter(None, [os.environ.get("PYTHONPATH")])]
    return {
        **_without_recording(), "PYTHONPATH": os.pathsep.join(paths), "COCKPIT_TEST_MAP_OUT": str(out),
        "COCKPIT_TEST_MAP_ROOT": str(root),
    }


def _run(command: list[str], cwd: Path, env: dict[str, str], code: int) -> str:
    done = subprocess.run(
        command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=SECONDS,
        check=False,
    )
    assert done.returncode == code, done.stdout
    return done.stdout


def _events(out: Path) -> set[tuple[str, ...]]:
    return {tuple(line.split("\t")) for path in out.iterdir() for line in path.read_text().splitlines()}


def _sample(tmp_path: Path, files: dict[str, str]) -> Path:
    """A folder holding `files`, the recorder in tests/tracer and an empty folder for its events."""
    root = tmp_path.resolve() / "sample"
    _write(root, files)
    (root / "tests" / "tracer").mkdir(parents=True)
    shutil.copy(TESTS / "tracer" / "sitecustomize.py", root / "tests" / "tracer" / "sitecustomize.py")
    (tmp_path / "out").mkdir()
    return root


def _record(root: Path, program: str) -> set[tuple[str, ...]]:
    out = root.parent / "out"
    _run([sys.executable, program], root, _recorder_env(root, out), 0)
    return _events(out)


WORK = '''\
def outer():
    def inner():
        return 1

    return inner()


class Box:
    def size(self):
        return 2

    class Lid:
        def open(self):
            return 3


def unused():
    return 4
'''


def test_the_recorder_names_the_code_that_ran_as_scopes_does(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "pkg/__init__.py": "", "pkg/work.py": WORK,
        "main.py": "from pkg import work\n\nwork.outer()\nwork.Box().size()\nwork.Box.Lid().open()\n",
    })
    events = _record(root, "main.py")
    ran = {name for kind, path, name in events if kind == "run" and path == "pkg/work.py"}
    # Class bodies run as code of their own; the map leaves them to the module, which ran around them.
    assert ran == {MODULE, "outer", "outer.<locals>.inner", "Box", "Box.size", "Box.Lid", "Box.Lid.open"}
    assert ran - {"Box", "Box.Lid"} <= set(scopes(WORK))
    assert {("run", "main.py", MODULE), ("run", "pkg/__init__.py", MODULE)} <= events


def test_an_import_is_neither_a_read_nor_a_listing_and_the_recorder_records_none_of_itself(tmp_path: Path) -> None:
    root = _sample(tmp_path, {"pkg/__init__.py": "", "pkg/work.py": WORK, "main.py": "from pkg import work\n"})
    assert _record(root, "main.py") == {
        ("run", "main.py", MODULE), ("run", "pkg/__init__.py", MODULE), ("run", "pkg/work.py", MODULE),
        ("run", "pkg/work.py", "Box"), ("run", "pkg/work.py", "Box.Lid"),
    }


def test_a_file_opened_as_data_is_a_read_python_files_included(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "data/config.json": "{}", "pkg/work.py": WORK,
        "main.py": "from pathlib import Path\n\nPath('data/config.json').read_text()\n"
                   "Path('pkg/work.py').read_text()\n",
    })
    events = _record(root, "main.py")
    assert {("read", "data/config.json", ""), ("read", "pkg/work.py", "")} <= events


def test_a_python_file_quoted_in_a_traceback_or_a_warning_is_not_a_read(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "main.py": "import traceback\nimport warnings\n\ntraceback.format_stack()\nwarnings.warn('quoted')\n",
    })
    assert not {event for event in _record(root, "main.py") if event[0] == "read"}


def test_a_listed_folder_is_recorded(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "data/a.json": "", "docs/b.md": "",
        "main.py": "import os\nfrom pathlib import Path\n\nos.listdir('data')\nlist(Path('docs').iterdir())\n"
                   "os.listdir()\n",
    })
    events = _record(root, "main.py")
    assert {("list", "data", ""), ("list", "docs", ""), ("list", ".", "")} <= events


@pytest.mark.parametrize(
    ("path", "function"), [("src/cockpit/app.py", "build_version"), ("src/cockpit/codex_worker.py", "code_stamp")]
)
def test_code_that_fingerprints_a_package_records_no_reads_or_listings(
    tmp_path: Path, path: str, function: str
) -> None:
    reader = (
        "from pathlib import Path\n\n\ndef {}(folder):\n    return [p.read_text() for p in Path(folder).iterdir()]\n"
    )
    folder, module = path.rsplit("/", 1)
    module = module.removesuffix(".py")
    root = _sample(tmp_path, {
        "data/a.txt": "a", "other/b.txt": "b", path: reader.format(function) + reader.format("other"),
        "main.py": f"import sys\n\nsys.path.insert(0, {folder!r})\nimport {module}\n\n{module}.{function}('data')\n"
                   f"{module}.other('other')\n",
    })
    events = _record(root, "main.py")
    assert {("read", "other/b.txt", ""), ("list", "other", "")} <= events
    assert not {event for event in events if event[1].startswith("data")}


@pytest.mark.parametrize(
    "path", [".venv/lib/a.txt", ".git/HEAD", "node_modules/pkg/index.js", ".pytest_cache/v/a", "pkg/__pycache__/a.txt"]
)
def test_tool_folders_inside_the_repository_are_not_recorded(tmp_path: Path, path: str) -> None:
    folder = str(Path(path).parent)
    root = _sample(tmp_path, {
        path: "", "main.py": f"import os\n\nopen({path!r}).read()\nos.listdir({folder!r})\n",
    })
    assert _record(root, "main.py") == {("run", "main.py", MODULE)}


CHILD = "open('data/config.json').read()\n"


def test_a_child_python_process_is_recorded_and_its_script_is_a_program(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "data/config.json": "{}", "tools/child.py": CHILD, "tools/bare.py": CHILD,
        "main.py": "import subprocess\nimport sys\n\nsubprocess.run([sys.executable, 'tools/child.py'], check=True)\n"
                   "subprocess.run([sys.executable, 'tools/bare.py'], check=True, env={'PATH': '/usr/bin'})\n",
    })
    events = _record(root, "main.py")
    assert {
        ("program", "tools/child.py", ""), ("run", "tools/child.py", MODULE), ("program", "tools/bare.py", ""),
        ("run", "tools/bare.py", MODULE), ("read", "data/config.json", ""),
    } <= events


def test_a_child_given_a_python_path_of_its_own_is_recorded_and_keeps_that_path(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "lib/helper.py": "", "tools/child.py": "import helper\n",
        "main.py": "import os\nimport subprocess\nimport sys\n\n"
                   "env = {**os.environ, 'PYTHONPATH': 'lib'}\n"
                   "subprocess.run([sys.executable, 'tools/child.py'], check=True, env=env)\n",
    })
    assert {("run", "tools/child.py", MODULE), ("run", "lib/helper.py", MODULE)} <= _record(root, "main.py")


def test_a_word_after_a_folder_given_with_C_names_a_file_in_that_folder(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "docs/guide.md": "", "tools/child.py": "pass\n",
        "main.py": "import subprocess\nimport sys\n\n"
                   "subprocess.run(['git', '-C', sys.argv[1], 'add', 'docs/guide.md'], check=True)\n"
                   "subprocess.run(['env', '-C', 'tools', sys.executable, 'child.py'], check=True)\n"
                   "subprocess.run(['grep', '-C', '3', '-c', 'x', 'docs/guide.md'], check=False)\n",
    })
    elsewhere = tmp_path / "elsewhere"
    _write(elsewhere, {"docs/guide.md": ""})
    _git(elsewhere, "init", "-q")
    out = tmp_path / "out"
    _run([sys.executable, "main.py", str(elsewhere)], root, _recorder_env(root, out), 0)
    programs = {path for kind, path, _ in _events(out) if kind == "program"}
    # The file git added sits in the other folder; the one grep searched is the repository's.
    assert programs == {"tools/child.py", "docs/guide.md"}
    main = (root / "main.py").read_text().replace("subprocess.run(['grep'", "pass  # subprocess.run(['grep'")
    (root / "main.py").write_text(main)
    shutil.rmtree(out)
    out.mkdir()
    _run([sys.executable, "main.py", str(elsewhere)], root, _recorder_env(root, out), 0)
    assert {path for kind, path, _ in _events(out) if kind == "program"} == {"tools/child.py"}


def test_a_route_function_fastapi_looks_up_for_its_errors_is_not_a_read(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "main.py": "from fastapi import FastAPI\nfrom fastapi.testclient import TestClient\n\napp = FastAPI()\n\n\n"
                   "@app.get('/x')\ndef x():\n    return {}\n\n\nassert TestClient(app).get('/x').status_code == 200\n",
    })
    assert not {event for event in _record(root, "main.py") if event[0] == "read"}


def test_a_test_that_records_a_child_of_its_own_reads_the_recorder(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "main.py": "import os\nimport subprocess\nimport sys\n\n"
                   "env = {**os.environ, 'COCKPIT_TEST_MAP_OUT': os.environ['ELSEWHERE']}\n"
                   "subprocess.run([sys.executable, '-c', 'pass'], check=True, env=env)\n",
    })
    (tmp_path / "elsewhere").mkdir()
    out = tmp_path / "out"
    _run([sys.executable, "main.py"], root, {**_recorder_env(root, out), "ELSEWHERE": str(tmp_path / "elsewhere")}, 0)
    assert ("read", "tests/tracer/sitecustomize.py", "") in _events(out)


def test_pytest_collecting_and_rewriting_a_test_file_is_neither_a_read_nor_a_listing(tmp_path: Path) -> None:
    root = _sample(tmp_path, {
        "pyproject.toml": "[tool.pytest.ini_options]\n", "tests/test_sample.py": "def test_sample():\n    assert 1\n",
    })
    out = tmp_path / "out"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_sample.py"]
    _run(command, root, _recorder_env(root, out), 0)
    events = _events(out)
    assert {("run", "tests/test_sample.py", MODULE), ("run", "tests/test_sample.py", "test_sample")} <= events
    assert not {event for event in events if event[0] == "list" or event[1].endswith(".py") and event[0] == "read"}


@pytest.mark.parametrize("missing", ["COCKPIT_TEST_MAP_OUT", "COCKPIT_TEST_MAP_ROOT"])
def test_without_both_variables_the_recorder_records_nothing(tmp_path: Path, missing: str) -> None:
    root = _sample(tmp_path, {"main.py": "open('main.py').read()\n"})
    out = tmp_path / "out"
    env = _recorder_env(root, out)
    del env[missing]
    _run([sys.executable, "main.py"], root, env, 0)
    assert list(out.iterdir()) == []


# The whole loop on a sample repository: record the map, change a function, run what the change affects.

CONFTEST = re.search(
    r"^from tests\.affected import \(.*?\)\n", (TESTS / "conftest.py").read_text(), re.MULTILINE | re.DOTALL
)


def _sample_repository(root: Path, tests: dict[str, str]) -> None:
    """A git repository at `root` with a small package, the selection's code from this checkout and `tests`."""
    assert CONFTEST is not None
    files = {
        ".gitignore": "__pycache__/\n",
        "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        "src/shapes/__init__.py": "",
        "src/shapes/area.py": "def square(side):\n    return side * side\n\n\ndef circle(radius):\n"
                              "    return 3 * radius * radius\n",
        "tests/conftest.py": CONFTEST.group(0),
        **{name: (TESTS / name.removeprefix("tests/")).read_text() for name in (
            "tests/__init__.py", "tests/affected.py", "tests/record.py", "tests/tracer/sitecustomize.py",
        )},
        **tests,
    }
    _repository(root, files)


SQUARE = "from shapes.area import square\n\n\ndef test_square():\n    assert square(2) == 4\n"
CIRCLE = "from shapes.area import circle\n\n\ndef test_circle():\n    assert circle(1) == 3\n"


def _pytest(root: Path, words: list[str], code: int) -> str:
    # Its own --basetemp: without one, a run that starts workers also clears older runs' folders out of the shared
    # temporary folder, which can take minutes on a slow disk.
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--basetemp={root.parent / 'basetemp'}", *words]
    return _run(command, root, dict(os.environ), code)


# Stands in for uv: gives the checkout it runs in this Python as its own, where uv would install one.
UV = f"""#!/bin/sh
[ "$*" = "sync --locked --extra test --quiet" ] || exit 2
mkdir -p .venv/bin
printf '#!/bin/sh\\nexec %s "$@"\\n' {shlex.quote(shlex.quote(sys.executable))} > .venv/bin/python
chmod +x .venv/bin/python
"""


def _record_map(root: Path, code: int) -> str:
    tools = root.parent / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "uv").write_text(UV)
    (tools / "uv").chmod(0o755)
    command = [sys.executable, "-m", "tests.record", "--commit", "HEAD", "--workers", "2"]
    return _run(command, root, {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}, code)


def test_a_recorded_map_runs_only_the_test_file_a_changed_function_affects(tmp_path: Path) -> None:
    root = tmp_path / "shapes"
    _sample_repository(root, {"tests/test_square.py": SQUARE, "tests/test_circle.py": CIRCLE})
    commit = _git(root, "rev-parse", "HEAD").strip()
    assert f"recorded 2 of 2 test files at {commit[:8]}" in _record_map(root, 0)
    tests = json.loads(affected.map_path(root).read_text())["tests"]
    assert tests["tests/test_square.py"]["run"]["src/shapes/area.py"] == [MODULE, "square"]
    assert tests["tests/test_circle.py"]["run"]["src/shapes/area.py"] == [MODULE, "circle"]

    output = _pytest(root, ["--affected", "-q", "-n", "0"], 0)
    assert "no tests ran" in output and "0 of 2 test files can be affected by the 0 files" in output
    assert "1 passed" in _pytest(root, ["--affected", "-q", "-n", "0", "tests/test_circle.py"], 0)

    _write(root, {"src/shapes/area.py": (root / "src/shapes/area.py").read_text().replace("side * side", "side**2")})
    for workers in ("0", "2"):
        output = _pytest(root, ["--affected", "-q", "-n", workers], 0)
        assert "1 passed" in output
        assert "1 of 2 test files can be affected by the 1 files" in output
        assert "tests/test_square.py: src/shapes/area.py: square" in output

    assert f"the test map is up to date at {commit[:8]}" in _record_map(root, 0)


def test_the_pytest_options_of_whoever_starts_a_recording_stay_out_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "shapes"
    _sample_repository(root, {"tests/test_square.py": SQUARE})
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    _record_map(root, 0)
    tests = json.loads(affected.map_path(root).read_text())["tests"]
    assert tests["tests/test_square.py"]["run"]["src/shapes/area.py"] == [MODULE, "square"]


# Runs the package in a Python process of its own, as a test of a command line does. The folder it adds last stands in
# for the checkout's installed package, which a PYTHONPATH outranks.
PROGRAM = "import sys; sys.path.append(sys.argv[1]); from shapes.area import square; assert square(2) == 4"
SQUARE_IN_A_CHILD = f'''\
import subprocess
import sys
from pathlib import Path


def test_square():
    subprocess.run([sys.executable, "-c", "{PROGRAM}", Path(__file__).parents[1] / "src"], check=True)
'''


def test_the_python_path_of_whoever_starts_a_recording_stays_out_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "shapes"
    _sample_repository(root, {"tests/test_square.py": SQUARE_IN_A_CHILD})
    other = tmp_path / "other" / "src"
    _write(other, {name: (root / "src" / name).read_text() for name in ("shapes/__init__.py", "shapes/area.py")})
    monkeypatch.setenv("PYTHONPATH", str(other), prepend=os.pathsep)
    _record_map(root, 0)
    tests = json.loads(affected.map_path(root).read_text())["tests"]
    assert tests["tests/test_square.py"]["run"]["src/shapes/area.py"] == [MODULE, "square"]


def test_a_test_file_that_fails_gets_no_map_entry_and_so_always_runs(tmp_path: Path) -> None:
    root = tmp_path / "shapes"
    broken = "def test_broken():\n    assert False\n"
    _sample_repository(root, {"tests/test_square.py": SQUARE, "tests/test_broken.py": broken})
    output = _pytest(root, ["--affected", "--collect-only", "-q", "-n", "0"], 0)
    assert "2 tests collected" in output and "so every test file runs" in output

    assert "FAILED tests/test_broken.py" in _record_map(root, 1)
    assert set(json.loads(affected.map_path(root).read_text())["tests"]) == {"tests/test_square.py"}
    output = _pytest(root, ["--affected", "--collect-only", "-q", "-n", "0"], 0)
    assert "tests/test_broken.py::test_broken" in output and "1 test collected" in output
    assert "tests/test_broken.py: not in the test map" in output

    assert "recorded 1 of 2 test files" in _record_map(root, 1)


def test_a_test_file_that_holds_no_test_fails_the_recording(tmp_path: Path) -> None:
    root = tmp_path / "shapes"
    _sample_repository(root, {"tests/test_square.py": SQUARE, "tests/test_empty.py": "import shapes.area\n"})
    assert "FAILED tests/test_empty.py" in _record_map(root, 1)
    assert set(json.loads(affected.map_path(root).read_text())["tests"]) == {"tests/test_square.py"}


def test_a_run_that_collects_no_test_succeeds_only_when_the_selection_left_none_to_run(tmp_path: Path) -> None:
    root = tmp_path / "shapes"
    tests = {"tests/test_square.py": SQUARE, "tests/round/__init__.py": "", "tests/round/test_circle.py": CIRCLE}
    _sample_repository(root, tests)
    _record_map(root, 0)
    filtered = ["--affected", "-q", "-n", "0", "-k", "no_such_test"]
    # No test file is affected yet. pytest still collects a file the command names, and the filter leaves none of
    # its tests, as it would without --affected.
    _pytest(root, filtered, 0)
    _pytest(root, [*filtered, "tests/test_square.py"], 5)

    _write(root, {"src/shapes/area.py": (root / "src/shapes/area.py").read_text().replace("side * side", "side**2")})
    # tests/test_square.py is affected now, so a filter that leaves none of its tests is a mistake in the command.
    _pytest(root, filtered, 5)
    _pytest(root, [*filtered, "tests"], 5)
    _pytest(root, ["--affected", "-q", "-n", "2", "-m", "no_such_mark"], 5)
    assert "no tests ran" in _pytest(root, ["--affected", "-q", "-n", "0", "tests/round"], 0)


def test_a_test_file_that_fails_once_keeps_its_map_entry_and_the_recording_shows_the_failure(tmp_path: Path) -> None:
    root = tmp_path / "shapes"
    once = (
        "from pathlib import Path\n\n\ndef test_once():\n"
        f"    marker = Path({str(tmp_path / 'ran-before')!r})\n"
        "    seen = marker.exists()\n    marker.touch()\n    assert seen, 'the first time through'\n"
    )
    _sample_repository(root, {"tests/test_once.py": once})
    output = _record_map(root, 0)
    assert "FLAKY tests/test_once.py failed once and passed when run again" in output
    assert "the first time through" in output
    assert "FAILED tests/test_once.py::test_once" in output
    assert [line for line in output.splitlines() if line.startswith("FAILED")] == []
    assert set(json.loads(affected.map_path(root).read_text())["tests"]) == {"tests/test_once.py"}


def test_the_affected_flag_collects_in_this_repository_whatever_its_map_holds() -> None:
    command = [
        sys.executable, "-m", "pytest", "--affected", "--collect-only", "-q", "-n", "0", "tests/test_affected.py"
    ]
    _run(command, REPOSITORY, dict(os.environ), 0)
