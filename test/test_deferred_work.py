"""Exercise the inventory CLI with Git fixtures and a mocked issue tracker."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import Git

from forge_dashboard import cli
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.deferred_work import _apply_lock
from forge_dashboard.github.auth import AuthSource, GitHubAuth

REPO = "fixture/owned"
ISSUES = f"https://api.github.com/repos/{REPO}/issues"
LINK = f"https://github.com/{REPO}/issues/17"
MARKER = "TO" + "DO"
FIX = "FIX" + "ME"


@pytest.fixture
def checkout(tmp_path: Path, git: Git) -> Path:
    repo = tmp_path / "checkout"
    git.init(repo)
    git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    (repo / "source.py").write_bytes(f"value = 1  # {MARKER}: replace this\r\nanswer = 42".encode())
    (repo / "tracks.ts").write_text(
        f"const count = 0; /* {FIX}: first line\nsecond line */ const limit = 2;\n",
        encoding="utf-8",
        newline="\r\n",
    )
    (repo / f"{MARKER}.md").write_text("- First task\n- Second task\n", encoding="utf-8", newline="\n")
    (repo / "data.py").write_text(f'record = """\n# {FIX}: this is data\n"""\n', encoding="utf-8", newline="\n")
    git.commit_all(repo, "Seed deferred work")
    return repo


def scan(repo: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert cli.main(["deferred", "scan", str(repo), "--details"]) == 0
    result: dict[str, Any] = json.loads(capsys.readouterr().out)
    return result


def apply_args(repo: Path, tmp_path: Path, inventory: dict[str, object], entry: int) -> list[str]:
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"title": "Describe the task", "body": "Approved description."}), encoding="utf-8")
    return [
        "deferred",
        "apply",
        str(repo),
        "--repo",
        REPO,
        "--inventory",
        str(inventory_path),
        "--entry",
        str(entry),
        "--report",
        str(report),
        "--approve",
    ]


def issue(*, url: str = LINK, body: str = "", number: int = 17, **extra: object) -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {
        "number": number,
        "html_url": url,
        "title": "Describe the task",
        "body": body,
        "state": "open",
        "user": {"id": 123, "login": "fixture"},
        "created_at": now,
        "updated_at": now,
        **extra,
    }


def fake_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve() -> GitHubAuth:
        return GitHubAuth(AuthSource.ENVIRONMENT, "fixture-token")

    monkeypatch.setattr("forge_dashboard.deferred_work.resolve_auth", resolve)


def created_issue(request: httpx.Request, *, number: int = 17, url: str = LINK) -> httpx.Response:
    sent = json.loads(request.content)
    return httpx.Response(201, json=issue(number=number, url=url, body=sent["body"], title=sent["title"]))


def test_inventory_is_read_only_and_detail_requires_opt_in(
    checkout: Path, git: Git, capsys: pytest.CaptureFixture[str]
) -> None:
    before = git(checkout, "status", "--porcelain")
    (checkout / "untracked.py").write_text(f"# {MARKER}: not committed\n", encoding="utf-8")
    assert cli.main(["deferred", "scan", str(checkout)]) == 0
    assert json.loads(capsys.readouterr().out)["entries"] == 3
    details = scan(checkout, capsys)
    assert details["repo"] == REPO
    assert [entry["path"] for entry in details["entries"]] == [f"{MARKER}.md", "source.py", "tracks.ts"]
    assert git(checkout, "status", "--porcelain") == f"{before}?? untracked.py"


@pytest.mark.parametrize("selected", [1, 2, 3])
def test_verified_review_exports_exact_source_replacement_and_replays(
    checkout: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: int,
) -> None:
    details = scan(checkout, capsys)
    source = checkout / "source.py"
    source.write_bytes(b"\r\n" + source.read_bytes())
    moved = git.commit_all(checkout, "Move the approved comment")
    args = apply_args(checkout, tmp_path, details, selected)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        verify = router.get(f"{ISSUES}/17").respond(200, json=issue())
        assert cli.main(args) == 0
        first = capsys.readouterr().out
        assert cli.main(args) == 0
        assert capsys.readouterr().out == first
        assert create.call_count == 1
        assert verify.call_count >= 2
        sent = json.loads(create.calls.last.request.content)
        assert details["commit"] in sent["body"]
        assert "Approved description." in sent["body"]
        assert "replace this" not in sent["body"]
        assert not router.get(ISSUES, params={"state": "open"}).called
    assert git(checkout, "status", "--porcelain") == ""
    assert git(checkout, "rev-parse", "HEAD") == moved
    patch = tmp_path / "review.patch"
    patch.write_bytes(first.encode())
    git(checkout, "apply", "--check", str(patch))
    git(checkout, "apply", str(patch))
    if selected == 1:
        assert not (checkout / f"{MARKER}.md").exists()
        assert (checkout / f"{MARKER}.md.issue.md").read_text(encoding="utf-8") == f"{LINK}\n"
    else:
        assert (checkout / f"{MARKER}.md").read_bytes() == b"- First task\n- Second task\n"
    expected_source = (
        b"\r\nvalue = 1  # "
        + (f"See {LINK}.".encode() if selected == 2 else f"{MARKER}: replace this".encode())
        + b"\r\nanswer = 42"
    )
    assert source.read_bytes() == expected_source
    expected_ts = f"const count = 0; /* See {LINK}.\r\n*/ const limit = 2;\r\n".encode()
    if selected == 3:
        assert (checkout / "tracks.ts").read_bytes() == expected_ts
    else:
        assert git(checkout, "diff", "--", "tracks.ts") == ""
    git.commit_all(checkout, "Install the reviewed link")
    with respx.mock:
        assert cli.main(args) == 1
        assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "verified",
    [None, issue(url="https://github.com/fixture/other/issues/17"), issue(pull_request={}), issue(number=18)],
)
def test_unverified_link_leaves_the_source_intact(
    checkout: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verified: dict[str, object] | None,
) -> None:
    details = scan(checkout, capsys)
    args = apply_args(checkout, tmp_path, details, 2)
    original = (checkout / "source.py").read_bytes()
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        check = router.get(f"{ISSUES}/17")
        if verified is None:
            check.respond(404)
        else:
            check.respond(200, json=verified)
        assert cli.main(args) == 1
        assert capsys.readouterr().out == ""
        assert create.call_count == 1
        assert check.call_count == 1
    assert (checkout / "source.py").read_bytes() == original
    assert git(checkout, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    "change",
    [
        "approval",
        "origin",
        "repo-argument",
        "inventory-repo",
        "string",
        "statement",
        "ambiguous",
        "lock",
        "lock-path",
        "collision",
        "tamper",
    ],
)
def test_rejects_unapproved_or_stale_source_before_github(
    checkout: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden_credentials() -> GitHubAuth:
        pytest.fail("A rejected entry reached credential resolution")

    monkeypatch.setattr("forge_dashboard.deferred_work.resolve_auth", forbidden_credentials)
    details = scan(checkout, capsys)
    if change == "tamper":
        details["entries"][1]["start"] += 1
    if change == "inventory-repo":
        details["repo"] = "fixture/other"
    args = apply_args(checkout, tmp_path, details, 1 if change == "collision" else 2)
    if change == "repo-argument":
        args[args.index("--repo") + 1] = "fixture/other"
    if change == "approval":
        with pytest.raises(SystemExit, match="2"):
            cli.main(args[:-1])
        return
    if change == "origin":
        git(checkout, "remote", "set-url", "origin", "https://github.com/fixture/other.git")
    elif change in ("string", "statement", "ambiguous"):
        source = checkout / "source.py"
        old = source.read_bytes()
        if change == "string":
            source.write_bytes(b'value = """\n' + old + b'\n"""\n')
        elif change == "statement":
            source.write_bytes(old.replace(b"value = 1", b"value = 2"))
        else:
            source.write_bytes(old + b"\n" + old)
        git.commit_all(checkout, "Change the entry")
    elif change == "collision":
        (checkout / f"{MARKER}.md.issue.md").write_text("Existing file\n", encoding="utf-8")
        git.commit_all(checkout, "Add a conflicting file")
    elif change == "lock-path":
        (DataPaths.default().root / "deferred-apply.sqlite3").mkdir(parents=True)
    with respx.mock:
        if change == "lock":
            with _apply_lock(DataPaths.default()):
                assert cli.main(args) == 1
        else:
            assert cli.main(args) == 1
    assert capsys.readouterr().out == ""


def test_uncertain_create_waits_for_the_same_broker_receipt(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    fake_auth(monkeypatch)
    sent: list[dict[str, object]] = []

    def lost_response(request: httpx.Request) -> httpx.Response:
        outgoing = json.loads(request.content)
        sent.append(issue(body=outgoing["body"]))
        raise httpx.ReadTimeout("simulated lost response", request=request)

    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=lost_response)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        listing = router.route(method="GET", host="api.github.com", path=f"/repos/{REPO}/issues").respond(200, json=[])
        router.get(f"{ISSUES}/17").respond(200, json=issue())
        assert cli.main(args) == 1
        source = checkout / "source.py"
        source.write_bytes(b"\r\n" + source.read_bytes())
        git.commit_all(checkout, "Move the comment after the lost reply")
        assert cli.main(args) == 1
        assert capsys.readouterr().out == ""
        listing.respond(200, json=sent)
        assert cli.main(args) == 0
        assert LINK in capsys.readouterr().out
        assert create.call_count == 1


def test_origin_is_rechecked_next_to_the_post(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    fake_auth(monkeypatch)

    def change_origin(_request: httpx.Request) -> httpx.Response:
        git(checkout, "remote", "set-url", "origin", "https://github.com/fixture/other.git")
        return httpx.Response(200, json={"id": 123})

    with respx.mock(assert_all_called=False) as router:
        router.get("https://api.github.com/user").mock(side_effect=change_origin)
        request = router.post(ISSUES).respond(201, json=issue())
        assert cli.main(args) == 1
        assert not request.called
        assert capsys.readouterr().out == ""


def test_fresh_review_recovers_the_same_issue_and_rejects_a_changed_receipt(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    first = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        receipt = router.get(f"{ISSUES}/17").respond(404)
        assert cli.main(first) == 1
        assert capsys.readouterr().out == ""
        receipt.respond(301, headers={"Location": f"{ISSUES}/18"})
        router.get(f"{ISSUES}/18").respond(200, json=issue(number=18, url=LINK.removesuffix("17") + "18"))
        assert cli.main(first) == 1
        assert capsys.readouterr().out == ""
        git(checkout, "commit", "--allow-empty", "-m", "Advance the reviewed commit")
        fresh = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
        receipt.respond(200, json=issue())
        assert cli.main(fresh) == 0
        assert LINK in capsys.readouterr().out
        assert create.call_count == 1


@pytest.mark.parametrize("placement", ["inline", "standalone", "new"])
def test_independent_identical_comments_can_each_be_approved(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
    placement: str,
) -> None:
    source = checkout / "repeated.py"
    if placement == "inline":
        contents = "".join(f"value = {index}  # {MARKER}: document this\n" for index in range(3))
    elif placement == "new":
        contents = f"# {MARKER}: document this\nvalue = 0\n"
    else:
        contents = "".join(f"# {MARKER}: document this\nvalue = {index}\n" for index in range(3))
    source.write_text(contents, encoding="utf-8")
    git.commit_all(checkout, "Track three independent comments")
    inventory = scan(checkout, capsys)
    fake_auth(monkeypatch)
    indexes = [index for index, entry in enumerate(inventory["entries"], 1) if entry["path"] == source.name]
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        router.get(f"{ISSUES}/17").respond(200, json=issue())
        assert cli.main(apply_args(checkout, tmp_path, inventory, indexes[0])) == 0
        patch = tmp_path / "first.patch"
        patch.write_bytes(capsys.readouterr().out.encode())
        git(checkout, "apply", str(patch))
        git.commit_all(checkout, "Install the first link")
        if placement == "inline":
            second = indexes[1]
        else:
            if placement == "new":
                source.write_bytes(source.read_bytes() + f"\n# {MARKER}: document this\nvalue = 1\n".encode())
                git.commit_all(checkout, "Add a new comment with the same text")
            inventory = scan(checkout, capsys)
            second = indexes[0]
        next_link = LINK.removesuffix("17") + "18"
        create.mock(side_effect=lambda request: created_issue(request, number=18, url=next_link))
        router.get(f"{ISSUES}/18").respond(200, json=issue(number=18, url=next_link))
        assert cli.main(apply_args(checkout, tmp_path, inventory, second)) == 0
        assert next_link in capsys.readouterr().out
        assert create.call_count == 2


def test_relative_scan_ignores_inherited_repository_selection(
    checkout: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    expected = scan(checkout, capsys)
    other = tmp_path / "other"
    git.init(other)
    (other / "different.py").write_text(f"# {MARKER}: different project\n", encoding="utf-8")
    git.commit_all(other, "Commit other source")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(checkout))
    assert scan(Path(checkout.name), capsys) == expected


def test_scan_never_fetches_missing_blobs(
    checkout: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    git: Git,
) -> None:
    git(checkout, "config", "uploadpack.allowFilter", "true")
    partial = tmp_path / "partial"
    git(tmp_path, "clone", "--filter=blob:none", "--no-checkout", checkout.as_uri(), str(partial))
    git(partial, "remote", "rename", "origin", "fixture")
    git(partial, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    packs = partial / ".git" / "objects" / "pack"
    before = set(packs.iterdir())
    assert cli.main(["deferred", "scan", str(partial)]) == 1
    assert capsys.readouterr().out == ""
    assert set(packs.iterdir()) == before


def test_scan_uses_language_comment_boundaries(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    git: Git,
) -> None:
    examples = {
        "style.css": f"#{MARKER} {{ color: red; }}\n/* {MARKER}: change color */\n",
        "template.ts": "const value = \x60" + f"{MARKER} data $\x7b1 /* {MARKER}: count */}}" + "\x60;\n",
        "nested.rs": f"/* {MARKER}: fix /* reason */ final detail */\nfn main() {{}}\n",
        "broken.py": f'record = """\n# {MARKER}: in a string\n"""\n# {MARKER}: actual comment\nbroken = (\n',
    }
    for name, source in examples.items():
        (checkout / name).write_text(source, encoding="utf-8")
    git.commit_all(checkout, "Add examples of comments and strings")
    entries = [entry for entry in scan(checkout, capsys)["entries"] if entry["path"] in examples]
    assert [(entry["path"], entry["source"]) for entry in entries] == [
        ("broken.py", f"# {MARKER}: actual comment"),
        ("nested.rs", f"/* {MARKER}: fix /* reason */ final detail */"),
        ("style.css", f"/* {MARKER}: change color */"),
        ("template.ts", f"/* {MARKER}: count */"),
    ]


def test_language_parsers_and_git_attributes_keep_literal_data_out_of_the_inventory(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    git: Git,
) -> None:
    examples = {
        "continued.css": f'p::after {{ content: "x\\\n/* {MARKER} data */"; }}\n/* {MARKER}: real */\n',
        "script.sh": f'cat <<\'EOF\'\n# {MARKER} data\nEOF\nvalue="$(\n# {MARKER}: real\nprintf "value"\n)"\n',
        "regex.ts": "const t = \x60" + f'v $\x7b/[/*]/.test("*") ? 1 : 0 /* {MARKER}: real */}}' + "\x60;\n",
        "latin.py": f'# coding: latin-1\rrecord = "é"\r# {MARKER}: real\r',
        "tagged.go": f"//go:build {MARKER}\n\n/*line {MARKER}:42*/\npackage main\n// {MARKER}: real\n",
    }
    for name, contents in examples.items():
        encoding = "latin-1" if name == "latin.py" else "utf-8"
        (checkout / name).write_bytes(contents.encode(encoding))
    git.commit_all(checkout, "Track files with literal marker text")
    before = scan(checkout, capsys)
    (checkout / ".gitattributes").write_text("*.py -diff\n*.ts -diff\n", encoding="utf-8")
    assert scan(checkout, capsys) == before
    entries = [entry for entry in before["entries"] if entry["path"] in examples]
    assert [entry["source"] for entry in entries] == [
        f"/* {MARKER}: real */",
        f"# {MARKER}: real",
        f"/* {MARKER}: real */",
        f"# {MARKER}: real",
        f"// {MARKER}: real",
    ]


def test_invalid_create_response_cannot_bind_an_unrelated_existing_issue(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).respond(201, json=issue(url="https://github.com/fixture/other/issues/17"))
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        wrong_receipt = router.get(f"{ISSUES}/17").respond(200, json=issue())
        router.route(method="GET", host="api.github.com", path=f"/repos/{REPO}/issues").respond(200, json=[])
        assert cli.main(args) == 1
        assert cli.main(args) == 1
        assert capsys.readouterr().out == ""
        assert create.call_count == 1
        assert not wrong_receipt.called


def test_fresh_ambiguous_review_cannot_duplicate_an_unverified_issue(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    source = checkout / "source.py"
    repeated = f"# {MARKER}: document this\n"
    source.write_text(repeated + repeated, encoding="utf-8")
    git.commit_all(checkout, "Track two identical comments")
    original = scan(checkout, capsys)
    args = apply_args(checkout, tmp_path, original, 3)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        verify = router.get(f"{ISSUES}/17").respond(404)
        assert cli.main(args) == 1
        assert capsys.readouterr().out == ""
        source.write_text("\n" + repeated + repeated, encoding="utf-8")
        git.commit_all(checkout, "Shift both comments")
        verify.respond(200, json=issue())
        status = cli.main(args)
        replay = capsys.readouterr()
        if status == 0:
            patch = tmp_path / "duplicate.patch"
            patch.write_bytes(replay.out.encode())
            before = source.read_bytes()
            git(checkout, "apply", str(patch))
            assert f"# See {LINK}." == source.read_text(encoding="utf-8").splitlines()[2]
            source.write_bytes(before)
        else:
            assert "Git history changed" in replay.err
        fresh = scan(checkout, capsys)
        result = cli.main(apply_args(checkout, tmp_path, fresh, 3))
        retry = capsys.readouterr()
        assert LINK in retry.out if result == 0 else "earlier approval" in retry.err
        source.write_text(repeated, encoding="utf-8")
        git.commit_all(checkout, "Remove one indistinguishable comment")
        fresh = scan(checkout, capsys)
        result = cli.main(apply_args(checkout, tmp_path, fresh, 2))
        retry = capsys.readouterr()
        assert LINK in retry.out if result == 0 else "earlier approval" in retry.err
        assert create.call_count == 1


def test_replacement_refs_cannot_add_unrelated_paths_to_the_patch(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    base = git(checkout, "rev-parse", "HEAD")
    objects = checkout / ".git" / "objects"
    (checkout / "unrelated.txt").write_text("Unrelated work\n", encoding="utf-8")
    other = git.commit_all(checkout, "Add unrelated file")
    git(checkout, "reset", "--hard", base)
    git(checkout, "replace", base, other)
    git(checkout, "config", "diff.orderFile", "diff-order")
    (checkout / "diff-order").write_text("unrelated.txt\n", encoding="utf-8")
    before = set(objects.rglob("*"))
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        router.get(f"{ISSUES}/17").respond(200, json=issue())
        assert cli.main(args) == 0
        output = capsys.readouterr().out
        assert LINK in output
        assert "unrelated.txt" not in output
    assert set(objects.rglob("*")) == before


@pytest.mark.parametrize("inline", [False, True])
def test_deleted_comment_cannot_match_the_same_text_in_another_branch(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    git: Git,
    monkeypatch: pytest.MonkeyPatch,
    inline: bool,
) -> None:
    async def forbidden_credentials() -> GitHubAuth:
        pytest.fail("A stale approval reached credential resolution")

    monkeypatch.setattr("forge_dashboard.deferred_work.resolve_auth", forbidden_credentials)
    source = checkout / "source.py"
    ordinary = "        log()\n        return 1\n"
    marked = (
        f"        log()  # {MARKER}: add documentation\n        return 1\n"
        if inline
        else f"        log()\n        # {MARKER}: add documentation\n        return 1\n"
    )
    left = "def run(first, second):\n    if first:\n"
    right = "    if second:\n"
    source.write_text(left + marked + right + ordinary, encoding="utf-8")
    git.commit_all(checkout, "Track a comment in the first branch")
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    source.write_text(left + ordinary + right + marked, encoding="utf-8")
    git.commit_all(checkout, "Remove the reviewed comment and add a different comment")
    with respx.mock:
        assert cli.main(args) == 1
    assert capsys.readouterr().out == ""


def test_patch_preserves_encoding_and_markdown_container_prefixes(
    checkout: Path,
    capsysbinary: pytest.CaptureFixture[bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    python = checkout / "encoding.py"
    python.write_bytes(f'# coding: latin-1 # {MARKER}: reconsider encoding\nvalue = "é"\n'.encode("latin-1"))
    markdown = checkout / "quoted.md"
    markdown.write_text(
        f"> <!-- {MARKER}: explain this\n> more context\n> -->\n> Still in the quotation.\n", encoding="utf-8"
    )
    rust = checkout / "nested.rs"
    rust.write_text(f"fn main() {{}}\n/*** keep /* {MARKER}: explain */ */\n", encoding="utf-8")
    git.commit_all(checkout, "Add comments in declarations and quoted prose")
    assert cli.main(["deferred", "scan", str(checkout), "--details"]) == 0
    inventory = json.loads(capsysbinary.readouterr().out)
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        router.get(f"{ISSUES}/17").respond(200, json=issue())
        for index, entry in enumerate(inventory["entries"], 1):
            if entry["path"] not in {python.name, markdown.name, rust.name}:
                continue
            assert cli.main(apply_args(checkout, tmp_path, inventory, index)) == 0
            patch = tmp_path / f"source-{index}.patch"
            patch.write_bytes(capsysbinary.readouterr().out)
            git(checkout, "apply", str(patch))
    assert python.read_bytes().startswith(b"# coding: latin-1")
    compile(python.read_bytes(), str(python), "exec")
    assert markdown.read_text(encoding="utf-8").endswith(">\n> -->\n> Still in the quotation.\n")
    assert rust.read_text(encoding="utf-8") == f"fn main() {{}}\n/*** See {LINK}. */\n"


def test_unlinked_receipt_blocks_duplicate_after_neighboring_comment_is_linked(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    (checkout / "paired.ts").write_text(f"let n = 1; /* {MARKER} first */ /* {MARKER} second */\n", encoding="utf-8")
    git.commit_all(checkout, "Add two entries on one source line")
    inventory = scan(checkout, capsys)
    first, second = [i for i, entry in enumerate(inventory["entries"], 1) if entry["path"] == "paired.ts"]
    fake_auth(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        create = router.post(ISSUES).mock(side_effect=created_issue)
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        verify = router.get(f"{ISSUES}/17").respond(404)
        assert cli.main(apply_args(checkout, tmp_path, inventory, second)) == 1
        assert capsys.readouterr().out == ""
        next_link = LINK.removesuffix("17") + "18"
        create.mock(side_effect=lambda request: created_issue(request, number=18, url=next_link))
        router.get(f"{ISSUES}/18").respond(200, json=issue(number=18, url=next_link))
        assert cli.main(apply_args(checkout, tmp_path, inventory, first)) == 0
        patch = tmp_path / "first.patch"
        patch.write_bytes(capsys.readouterr().out.encode())
        git(checkout, "apply", str(patch))
        source = checkout / "paired.ts"
        source.write_bytes(source.read_bytes() + f'const unrelated = "{LINK}";\n'.encode())
        git.commit_all(checkout, "Install the verified neighboring link")
        fresh = scan(checkout, capsys)
        assert cli.main(apply_args(checkout, tmp_path, fresh, first)) == 1
        assert "earlier approval" in capsys.readouterr().err
        verify.respond(200, json=issue())
        assert cli.main(apply_args(checkout, tmp_path, inventory, second)) == 0
        assert f"/* See {LINK}. */" in capsys.readouterr().out
        assert create.call_count == 2


def test_apply_rejects_dashboard_storage_inside_the_source_checkout(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git: Git,
) -> None:
    args = apply_args(checkout, tmp_path, scan(checkout, capsys), 2)
    state = checkout / "dashboard-state"
    monkeypatch.setenv("FORGE_DASHBOARD_DATA_DIR", str(state))
    with respx.mock:
        assert cli.main(args) == 1
    assert "must be outside" in capsys.readouterr().err
    assert not state.exists()
    assert git(checkout, "status", "--porcelain") == ""
