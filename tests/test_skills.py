from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cockpit import spec, store
from tests.conftest import World

COCKPIT_SKILL = """---
name: cockpit
description: "How sessions use Cockpit."
---

# Cockpit

Sessions post steps.

```bash
cockpit step put

# a comment, not a heading
```

- One step at a time.
"""
REVIEW_SKILL = """---
name: example-skill
description: Review a PR.
---

# Review

Read the diff.
"""

# A file in the cockpit skill's references/ folder, with links to the skill's other files.
SWEEP_REFERENCE = """# Sweeps

The parent [SKILL.md](../SKILL.md) applies, with [Finishing](finishing.md#done) and [Gone](missing.md).

Sessions post steps.
"""
FINISHING_REFERENCE = """# Finishing

## Done

Close the item.
"""
# A file in a folder below the references/ folder, with links relative to its own folder.
GUIDE_REFERENCE = """# Pipelines

See [Sweeps](../sweep.md#sweeps), the [skill](../../SKILL.md), [Batches](batches.md) and [Away](../../../example-skill/SKILL.md).
"""


def git(repo: Path, *command: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True, text=True).stdout


def clone(remote: Path, target: Path) -> Path:
    subprocess.run(["git", "clone", "-q", "-b", "skills", str(remote), str(target)], check=True, capture_output=True)
    git(target, "config", "user.name", "Test")
    git(target, "config", "user.email", "test@example.test")
    return target


@pytest.fixture
def remote(world: World, tmp_path: Path) -> Path:
    """A bare remote with skills/ on branch skills, cloned where the app reads them."""
    remote = tmp_path / "skills-remote.git"
    seed = tmp_path / "skills-seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "skills", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "skills", str(seed)], check=True)
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.test")
    for name, text in (("cockpit", COCKPIT_SKILL), ("example-skill", REVIEW_SKILL)):
        (seed / "skills" / name).mkdir(parents=True)
        (seed / "skills" / name / "SKILL.md").write_text(text)
    references = seed / "skills" / "cockpit" / "references"
    references.mkdir()
    (references / "sweep.md").write_text(SWEEP_REFERENCE)
    (references / "finishing.md").write_text(FINISHING_REFERENCE)
    (references / "pipelines").mkdir()
    (references / "pipelines" / "README.md").write_text(GUIDE_REFERENCE)
    (references / "pipelines" / "batches.md").write_text("# Batches\n")
    # Neither is a reference the page shows: a name outside the pattern, and a file that is not Markdown.
    (references / "my notes.md").write_text("# Notes\n")
    (references / "data.json").write_text("{}\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "skills")
    git(seed, "push", "-q", str(remote), "skills")
    clone(remote, tmp_path / "skills-repo")
    return remote


def comment(world: World, target: str) -> None:
    posted = world.client.post(
        "/api/feedback",
        json={"text": "Too long", "target": target, "quote": "Sessions post steps.", "detail": "", "step_id": None, "item_id": None, "seconds": 40},
        headers=world.user(),
    )
    assert posted.status_code == 200


def test_skills_are_listed_with_description_length_and_unread_comments(world: World, remote: Path) -> None:
    comment(world, "skill:cockpit:Cockpit:Sessions post steps.")
    listed = world.client.get("/api/skills").json()
    assert [(skill["name"], skill["description"], skill["unread_comments"]) for skill in listed["skills"]] == [
        ("cockpit", "How sessions use Cockpit.", 1),
        ("example-skill", "Review a PR.", 0),
    ]
    assert listed["skills"][1]["words"] == len(REVIEW_SKILL.split())
    assert world.client.get("/skills").status_code == 200
    assert world.client.get("/skills/cockpit").status_code == 200


def test_a_skill_shows_frontmatter_and_code_whole_with_comments_on_blocks(world: World, remote: Path) -> None:
    comment(world, "skill:cockpit:Cockpit:Sessions post steps.")
    page = world.client.get("/api/skills/cockpit").json()
    assert [block["kind"] for block in page["blocks"]] == ["code", "heading", "paragraph", "code", "item"]
    front, _, paragraph, fence, _ = page["blocks"]
    assert front["text"].startswith("---\nname: cockpit") and front["text"].endswith("\n---")
    assert "# a comment, not a heading" in fence["text"] and fence["label"] == "a code block under Cockpit"
    assert paragraph["key"] == "skill:cockpit:Cockpit:Sessions post steps."
    assert [entry["text"] for entry in paragraph["comments"]] == ["Too long"]
    assert page["unplaced_comments"] == []


def test_user_edit_of_a_skill_is_committed_and_pushed_on_top_of_newer_work(world: World, remote: Path, tmp_path: Path) -> None:
    other = clone(remote, tmp_path / "elsewhere")
    (other / "skills" / "example-skill" / "SKILL.md").write_text(REVIEW_SKILL + "\nThen the tests.\n")
    git(other, "commit", "-q", "-am", "example-skill: tests")
    git(other, "push", "-q", "origin", "skills")

    response = world.client.post(
        "/api/skills/cockpit/part",
        json={"old": "Sessions post steps.", "new": "Sessions post short steps."},
        headers=world.user(),
    )
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()
    pushed = subprocess.run(
        ["git", "--git-dir", str(remote), "log", "--format=%s", "skills"], check=True, capture_output=True, text=True
    ).stdout.split("\n")
    assert pushed[:2] == ["cockpit: Sam edited a paragraph under Cockpit on Cockpit", "example-skill: tests"]
    text = (tmp_path / "skills-repo" / "skills" / "cockpit" / "SKILL.md").read_text()
    assert "Sessions post short steps." in text


def test_only_user_edits_a_skill_and_only_skills_that_exist(world: World, remote: Path) -> None:
    edit = {"old": "Sessions post steps.", "new": "x"}
    assert world.client.post("/api/skills/cockpit/part", json=edit, headers=world.agent()).status_code == 403
    assert world.client.get("/api/skills/missing").status_code == 404
    assert world.client.get("/api/skills/Not_A_Skill").status_code == 404
    assert world.client.post("/api/skills/missing/part", json=edit, headers=world.user()).status_code == 404


def test_a_whole_skill_edit_is_pushed_once_and_a_stale_or_empty_one_is_refused(
    world: World, remote: Path, tmp_path: Path
) -> None:
    page = world.client.get("/api/skills/example-skill").json()
    whole = {"version": page["version"], "text": page["text"] + "\nThen the tests.\n"}
    assert world.client.put("/api/skills/example-skill", json=whole, headers=world.agent()).status_code == 403
    response = world.client.put("/api/skills/example-skill", json=whole, headers=world.user())
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()
    pushed = git(remote, "log", "--format=%s", "skills").splitlines()
    assert pushed[0].startswith("example-skill: Sam edited ")
    assert (tmp_path / "skills-repo" / "skills" / "example-skill" / "SKILL.md").read_text().endswith("Then the tests.\n")
    stale = world.client.put("/api/skills/example-skill", json=whole | {"text": "Other words.\n"}, headers=world.user())
    assert stale.status_code == 409
    fresh = world.client.get("/api/skills/example-skill").json()["version"]
    empty = world.client.put("/api/skills/example-skill", json={"version": fresh, "text": " \n"}, headers=world.user())
    assert empty.status_code == 400
    assert git(remote, "log", "--format=%s", "skills").splitlines() == pushed


def test_a_skill_edit_waits_for_the_checkout_to_be_on_the_skills_branch(world: World, remote: Path, tmp_path: Path) -> None:
    git(tmp_path / "skills-repo", "switch", "-q", "-c", "elsewhere")
    response = world.client.post(
        "/api/skills/cockpit/part", json={"old": "Sessions post steps.", "new": "x"}, headers=world.user()
    )
    assert response.status_code == 409 and "is on elsewhere, not skills" in response.json()["detail"]


def test_uncommitted_work_that_clashes_with_the_pull_stops_a_skill_edit_without_conflict_markers(world: World, remote: Path, tmp_path: Path) -> None:
    """The pull succeeds while putting back clashing work with conflict markers. The skills
    checkout still sets uncommitted work aside; the deploy checkout refuses it (CODE-8)."""
    skill = Path("skills") / "cockpit" / "SKILL.md"
    other = clone(remote, tmp_path / "elsewhere")
    (other / skill).write_text(COCKPIT_SKILL.replace("One step at a time.", "Two steps at a time."))
    git(other, "commit", "-q", "-am", "cockpit upstream")
    git(other, "push", "-q", "origin", "skills")
    checkout = tmp_path / "skills-repo"
    (checkout / skill).write_text(COCKPIT_SKILL.replace("One step at a time.", "Three steps at a time."))

    edit = {"old": "Sessions post steps.", "new": "Sessions post short steps."}
    response = world.client.post("/api/skills/cockpit/part", json=edit, headers=world.user())
    assert response.status_code == 409 and "kept in git's stash" in response.json()["detail"], response.json()
    text = (checkout / skill).read_text()
    assert "<<<<<<<" not in text and "Two steps" in text
    assert "Three steps" in git(checkout, "stash", "show", "-p")
    assert git(checkout, "diff", "--name-only", "--diff-filter=U") == ""
    pushed = subprocess.run(
        ["git", "--git-dir", str(remote), "log", "--format=%s", "skills"], check=True, capture_output=True, text=True
    ).stdout.split("\n")
    assert pushed[0] == "cockpit upstream"


def test_a_clash_on_an_oddly_named_file_or_one_deleted_upstream_leaves_the_skills_checkout_usable(world: World, remote: Path, tmp_path: Path) -> None:
    """Such files once stayed unmerged, or took a neighbour along."""
    checkout = tmp_path / "skills-repo"
    # A leading space and brackets: once trimmed, and read as a pattern that also matched " a 1.md".
    note = " a [1].md"
    for name in (note, " a 1.md", "old.md"):
        (checkout / name).write_text("one\n")
    git(checkout, "add", "--", note, " a 1.md", "old.md")
    git(checkout, "commit", "-q", "-m", "Two files")
    git(checkout, "push", "-q", "origin", "skills")
    other = clone(remote, tmp_path / "elsewhere")
    (other / note).write_text("two\n")
    git(other, "rm", "-q", "old.md")
    git(other, "commit", "-q", "-am", "Upstream")
    git(other, "push", "-q", "origin", "skills")
    (checkout / note).write_text("three\n")
    (checkout / " a 1.md").write_text("mine\n")
    (checkout / "old.md").write_text("three\n")

    edit = {"old": "Sessions post steps.", "new": "Sessions post short steps."}
    response = world.client.post("/api/skills/cockpit/part", json=edit, headers=world.user())
    assert response.status_code == 409 and "fixing by hand" not in response.json()["detail"], response.json()
    assert git(checkout, "diff", "--name-only", "--diff-filter=U") == ""
    assert (checkout / note).read_text() == "two\n" and not (checkout / "old.md").exists()
    assert (checkout / " a 1.md").read_text() == "mine\n"
    # With the clash cleared, the next edit goes through and is pushed.
    response = world.client.post("/api/skills/cockpit/part", json=edit, headers=world.user())
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()


def test_a_skill_lists_its_references_and_each_opens_with_comments_of_its_own(world: World, remote: Path) -> None:
    comment(world, "skill:cockpit:Cockpit:Sessions post steps.")
    comment(world, "skill:cockpit/references/sweep.md:Sweeps:Sessions post steps.")
    skill = world.client.get("/api/skills/cockpit").json()
    assert skill["references"] == [
        {"file": "finishing.md", "unread_comments": 0},
        {"file": "pipelines/README.md", "unread_comments": 0},
        {"file": "pipelines/batches.md", "unread_comments": 0},
        {"file": "sweep.md", "unread_comments": 1},
    ]
    assert [entry["text"] for block in skill["blocks"] for entry in block["comments"]] == ["Too long"]
    assert skill["unplaced_comments"] == []

    page = world.client.get("/api/skills/cockpit/references/sweep.md").json()
    assert page["text"] == SWEEP_REFERENCE and page["references"] == skill["references"]
    paragraph = page["blocks"][2]
    assert paragraph["key"] == "skill:cockpit/references/sweep.md:Sweeps:Sessions post steps."
    assert [entry["text"] for entry in paragraph["comments"]] == ["Too long"] and page["unplaced_comments"] == []
    # Links to the skill's other files open their pages; one to a file the skill does not have keeps its words.
    links = page["blocks"][1]["html"]
    assert '<a href="/skills/cockpit">SKILL.md</a>' in links
    assert '<a href="/skills/cockpit/references/finishing.md#done">Finishing</a>' in links
    assert "and Gone." in links and "missing.md" not in links
    # Both comments count toward the skill in the list.
    assert world.client.get("/api/skills").json()["skills"][0]["unread_comments"] == 2
    assert world.client.get("/skills/cockpit/references/sweep.md").status_code == 200


def test_skill_links_open_the_reference_pages(world: World, remote: Path, tmp_path: Path) -> None:
    checkout = tmp_path / "skills-repo" / "skills" / "cockpit"
    (checkout / "SKILL.md").write_text(COCKPIT_SKILL + "\nSee [Sweeps](references/sweep.md#sweeps) and [up](../cockpit/SKILL.md).\n")
    html = world.client.get("/api/skills/cockpit").json()["blocks"][-1]["html"]
    assert html == '<p>See <a href="/skills/cockpit/references/sweep.md#sweeps">Sweeps</a> and up.</p>\n'


def test_a_reference_in_a_folder_below_references_opens_with_links_relative_to_it(world: World, remote: Path, tmp_path: Path) -> None:
    checkout = tmp_path / "skills-repo" / "skills" / "cockpit"
    (checkout / "SKILL.md").write_text(COCKPIT_SKILL + "\nSee the [Pipelines guide](references/pipelines/README.md).\n")
    html = world.client.get("/api/skills/cockpit").json()["blocks"][-1]["html"]
    assert html == '<p>See the <a href="/skills/cockpit/references/pipelines/README.md">Pipelines guide</a>.</p>\n'

    comment(world, "skill:cockpit/references/pipelines/README.md:Pipelines:Sessions post steps.")
    page = world.client.get("/api/skills/cockpit/references/pipelines/README.md").json()
    assert page["text"] == GUIDE_REFERENCE
    assert page["blocks"][0]["key"] == "skill:cockpit/references/pipelines/README.md:#Pipelines"
    assert {"file": "pipelines/README.md", "unread_comments": 1} in page["references"]
    links = page["blocks"][1]["html"]
    assert '<a href="/skills/cockpit/references/sweep.md#sweeps">Sweeps</a>' in links
    assert '<a href="/skills/cockpit">skill</a>' in links
    assert '<a href="/skills/cockpit/references/pipelines/batches.md">Batches</a>' in links
    # A link that climbs out of the skill's folder keeps its words, even to another skill's file.
    assert "and Away." in links and "example-skill" not in links
    assert world.client.get("/skills/cockpit/references/pipelines/README.md").status_code == 200

    edit = {"old": "# Pipelines", "new": "# Pipelines guide"}
    response = world.client.post("/api/skills/cockpit/references/pipelines/README.md/part", json=edit, headers=world.user())
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()
    assert (checkout / "references" / "pipelines" / "README.md").read_text().startswith("# Pipelines guide\n")


def test_a_reference_that_links_out_of_the_references_folder_is_not_shown(world: World, remote: Path, tmp_path: Path) -> None:
    references = tmp_path / "skills-repo" / "skills" / "cockpit" / "references"
    (references / "elsewhere.md").symlink_to(tmp_path / "skills-repo" / "skills" / "example-skill" / "SKILL.md")
    (references / "outside").symlink_to(tmp_path / "skills-repo" / "skills" / "example-skill", target_is_directory=True)
    files = [entry["file"] for entry in world.client.get("/api/skills/cockpit").json()["references"]]
    assert not any(file.startswith(("elsewhere", "outside")) for file in files), files
    assert world.client.get("/api/skills/cockpit/references/elsewhere.md").status_code == 404
    assert world.client.get("/api/skills/cockpit/references/outside/SKILL.md").status_code == 404


def test_a_reference_that_links_to_another_reference_is_not_shown(world: World, remote: Path, tmp_path: Path) -> None:
    references = tmp_path / "skills-repo" / "skills" / "cockpit" / "references"
    (references / "alias.md").symlink_to(references / "finishing.md")
    files = [entry["file"] for entry in world.client.get("/api/skills/cockpit").json()["references"]]
    assert "alias.md" not in files and "finishing.md" in files, files
    assert world.client.get("/api/skills/cockpit/references/alias.md").status_code == 404


def test_a_skill_whose_skill_file_is_a_link_is_not_listed(world: World, remote: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.md"
    outside.write_text("---\nname: secret\ndescription: Words from outside the checkout.\n---\n")
    skill_md = tmp_path / "skills-repo" / "skills" / "example-skill" / "SKILL.md"
    skill_md.unlink()
    skill_md.symlink_to(outside)
    assert [skill["name"] for skill in world.client.get("/api/skills").json()["skills"]] == ["cockpit"]


def test_a_link_loop_the_pull_brought_stops_an_edit_as_a_conflict(world: World, remote: Path, tmp_path: Path) -> None:
    other = clone(remote, tmp_path / "other")
    loop = other / "skills" / "cockpit" / "references" / "finishing.md"
    loop.unlink()
    loop.symlink_to("finishing.md")
    git(other, "add", str(loop))
    git(other, "commit", "-qm", "finishing.md a loop")
    git(other, "push", "-q", "origin", "skills")
    edit = {"old": "# Finishing", "new": "# Finishing up"}
    response = world.client.post("/api/skills/cockpit/references/finishing.md/part", json=edit, headers=world.user())
    assert response.status_code == 409, response.json()
    files = [entry["file"] for entry in world.client.get("/api/skills/cockpit").json()["references"]]
    assert "finishing.md" not in files, files


def test_a_references_folder_that_is_a_link_shows_no_references(world: World, remote: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.md").write_text("# Notes\n")
    (tmp_path / "skills-repo" / "skills" / "example-skill" / "references").symlink_to(elsewhere, target_is_directory=True)
    assert world.client.get("/api/skills/example-skill").json()["references"] == []
    assert world.client.get("/api/skills/example-skill/references/notes.md").status_code == 404


def test_an_edit_writes_nothing_through_a_folder_the_pull_made_a_link(world: World, remote: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "README.md").write_text(GUIDE_REFERENCE)
    other = clone(remote, tmp_path / "other")
    pipelines = other / "skills" / "cockpit" / "references" / "pipelines"
    git(other, "rm", "-rq", str(pipelines))
    pipelines.symlink_to(outside, target_is_directory=True)
    git(other, "add", str(pipelines))
    git(other, "commit", "-qm", "pipelines elsewhere")
    git(other, "push", "-q", "origin", "skills")
    edit = {"old": "# Pipelines", "new": "# Pipelines guide"}
    response = world.client.post("/api/skills/cockpit/references/pipelines/README.md/part", json=edit, headers=world.user())
    assert response.status_code == 409, response.json()
    assert (outside / "README.md").read_text() == GUIDE_REFERENCE


def test_an_edit_writes_nothing_through_a_skill_folder_the_pull_made_a_link(world: World, remote: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    other = clone(remote, tmp_path / "other")
    skill = other / "skills" / "cockpit"
    shutil.copytree(skill, outside)
    git(other, "rm", "-rq", str(skill))
    skill.symlink_to(outside, target_is_directory=True)
    git(other, "add", str(skill))
    git(other, "commit", "-qm", "cockpit skill elsewhere")
    git(other, "push", "-q", "origin", "skills")
    edit = {"old": "Sessions post steps.", "new": "Sessions post short steps."}
    response = world.client.post("/api/skills/cockpit/part", json=edit, headers=world.user())
    assert response.status_code == 409, response.json()
    assert (outside / "SKILL.md").read_text() == COCKPIT_SKILL


def test_a_skill_file_the_pull_made_a_link_is_neither_edited_nor_shown(world: World, remote: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.md"
    outside.write_text(COCKPIT_SKILL)
    other = clone(remote, tmp_path / "other")
    skill_md = other / "skills" / "cockpit" / "SKILL.md"
    skill_md.unlink()
    skill_md.symlink_to(outside)
    git(other, "add", str(skill_md))
    git(other, "commit", "-qm", "SKILL.md elsewhere")
    git(other, "push", "-q", "origin", "skills")
    edit = {"old": "Sessions post steps.", "new": "Sessions post short steps."}
    response = world.client.post("/api/skills/cockpit/part", json=edit, headers=world.user())
    assert response.status_code == 409, response.json()
    assert outside.read_text() == COCKPIT_SKILL
    assert world.client.get("/api/skills/cockpit", headers=world.user()).status_code == 404


def test_user_edit_of_a_reference_is_committed_and_pushed(world: World, remote: Path, tmp_path: Path) -> None:
    edit = {"old": "Sessions post steps.", "new": "Sessions post short steps."}
    response = world.client.post("/api/skills/cockpit/references/sweep.md/part", json=edit, headers=world.user())
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()
    reference = tmp_path / "skills-repo" / "skills" / "cockpit" / "references" / "sweep.md"
    assert "Sessions post short steps." in reference.read_text()
    assert "Sessions post steps." in (tmp_path / "skills-repo" / "skills" / "cockpit" / "SKILL.md").read_text()
    page = world.client.get("/api/skills/cockpit/references/sweep.md").json()
    whole = {"version": page["version"], "text": page["text"] + "\nThen stop.\n"}
    response = world.client.put("/api/skills/cockpit/references/sweep.md", json=whole, headers=world.user())
    assert response.status_code == 200 and response.json()["committed"] is True, response.json()
    pushed = subprocess.run(
        ["git", "--git-dir", str(remote), "log", "--format=%s", "skills"], check=True, capture_output=True, text=True
    ).stdout.split("\n")
    assert pushed[1] == "cockpit/references/sweep.md: Sam edited a paragraph under Sweeps on Cockpit"
    assert reference.read_text().endswith("Then stop.\n")
    assert world.client.put("/api/skills/cockpit/references/sweep.md", json=whole, headers=world.agent()).status_code == 403
    assert world.client.post("/api/skills/cockpit/references/sweep.md/part", json=edit, headers=world.agent()).status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        "/api/skills/cockpit/references/missing.md",
        "/api/skills/cockpit/references/my%20notes.md",
        "/api/skills/cockpit/references/pipelines",
        "/api/skills/cockpit/references/pipelines/missing.md",
        "/api/skills/cockpit/references/pipelines/..%2F..%2FSKILL.md",
        "/api/skills/cockpit/references/pipelines%2F..%2F..%2F..%2Fexample-skill%2FSKILL.md",
        "/api/skills/cockpit/references/%2Fetc%2Fpasswd.md",
        "/api/skills/cockpit/references/data.json",
        "/api/skills/cockpit/references/sweep",
        "/api/skills/cockpit/references/..%2FSKILL.md",
        "/api/skills/cockpit/references/..%2F..%2Fexample-skill%2FSKILL.md",
        "/api/skills/cockpit/references/%2E%2E",
        "/api/skills/example-skill/references/sweep.md",
        "/api/skills/missing/references/sweep.md",
    ],
)
def test_only_a_skills_own_reference_files_open(world: World, remote: Path, path: str) -> None:
    assert world.client.get(path).status_code == 404
    assert world.client.post(f"{path}/part", json={"old": "x", "new": "y"}, headers=world.user()).status_code == 404


def test_a_skill_file_outside_the_pattern_is_refused(tmp_path: Path) -> None:
    (tmp_path / "skills" / "cockpit" / "references").mkdir(parents=True)
    (tmp_path / "skills" / "cockpit" / "SKILL.md").write_text("# Cockpit\n")
    (tmp_path / "skills" / "secret.md").write_text("# Secret\n")
    (tmp_path / "skills" / "cockpit" / "references" / "deep").mkdir()
    for file in (
        "../secret.md", "references/../../secret.md", "references/deep/../../../secret.md", "references/./deep/x.md",
        "references//x.md", "/etc/passwd", "references/", "references/deep/", "SKILL.md/",
    ):
        with pytest.raises(store.NotFound):
            spec.skill_doc(tmp_path, "skills", "skills", "cockpit", file)
    assert spec.skill_doc(tmp_path, "skills", "skills", "cockpit", "SKILL.md").key_prefix == "skill:cockpit:"


def test_a_skills_folder_set_outside_the_checkout_lists_no_skill(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "outside" / "secret").mkdir(parents=True)
    (tmp_path / "outside" / "secret" / "SKILL.md").write_text("# Secret\n")
    assert spec.skills(tmp_path / "repo", "../outside") == []


def test_a_folded_description_reads_as_one_line() -> None:
    head = "---\nname: cockpit\ndescription: >-\n  Read and update Cockpit,\n  the user's work page.\nmetadata: x"
    assert spec.frontmatter_description(head) == "Read and update Cockpit, the user's work page."
    assert spec.frontmatter_description('---\ndescription: "Review a PR."') == "Review a PR."
