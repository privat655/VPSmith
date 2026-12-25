import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .tools import ProcessOptions, run

_USERNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_OBJECT_ID = re.compile(r"[0-9a-fA-F]{40,64}")
# fsmonitor would run a configured command even for read-only status on page render. Only the https
# (GitHub) and file (local test remotes) transports exist for Studio; ext/fd/ssh never run a command.
_GIT = (
    "git",
    "-c",
    "core.fsmonitor=false",
    # Automatic gc in the foreground: a detached gc could leave gc.pid in a sealed or exported .git.
    "-c",
    "gc.autoDetach=false",
    "-c",
    "http.lowSpeedLimit=1",
    "-c",
    "http.lowSpeedTime=15",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "protocol.file.allow=always",
)
_GITHUB_CREDENTIAL = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
# GitHub calls run under the project lock: a hanging connection must not freeze Studio. Package
# repositories are small, and stalled transfers already end after http.lowSpeedTime.
REMOTE_TIMEOUT = 120
# The overview's status refresh only informs; on a poor network it gives up long before a sync would.
STATUS_TIMEOUT = 20
_REMOTE_COMMANDS = frozenset({"clone", "fetch", "ls-remote", "pull", "push"})
# Only Studio's own configuration applies: a station user's ~/.gitconfig or /etc/gitconfig (insteadOf
# rewrites, commit signing, a hooks path) is no project setting. Status calls take no optional index
# lock, so rendering a page never writes the repository.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}
_WRITE_ACCESS = {("PRIVATE", "ADMIN"), ("PRIVATE", "MAINTAIN"), ("PRIVATE", "WRITE")}
_TREE_MODES = {"100644", "100755", "120000"}
_MAX_FILE_HISTORY = 100


class GitSyncError(RuntimeError):
    pass


class GitBehindError(GitSyncError):
    """GitHub holds newer commits: the change is committed locally, its push held back; Studio never merges."""


class GitConflictError(GitSyncError):
    """Rebasing the local commits onto GitHub's state hit a real conflict; nothing was changed."""

    def __init__(self, files: tuple[str, ...]):
        super().__init__(
            f"Konflikt in {', '.join(files) or 'unbekannten Dateien'}; Studio hat nichts geändert. Lade deine Commits "
            "als Patch herunter, übernimm den GitHub-Stand und trage deine Änderung danach erneut ein."
        )
        self.files = files


@dataclass(frozen=True)
class GitStatus:
    branch: str
    ahead: int
    behind: int
    dirty: bool
    tags_rejected: bool = False  # the fetch kept a local tag that GitHub rewrote (see _fetch)

    @property
    def in_sync(self) -> bool:
        """The repository has no change without a commit, and no commit to push or pull."""
        return not (self.dirty or self.ahead or self.behind)


@dataclass(frozen=True, slots=True)
class FileRevision:
    commit: str
    committed_at: str
    subject: str


@dataclass(frozen=True)
class GitRepo:
    """The directory where Git operates, and how Studio starts Git there.

    `token` is the GitHub PAT, or `None` for local Git. `execute` starts each process.
    """

    path: Path
    token: str | None = field(repr=False)
    execute: Callable = run

    def resolved(self) -> "GitRepo":
        return replace(self, path=self.path.resolve())


@dataclass(frozen=True)
class _Step:
    """The name of a command in error messages, its exit codes that are not an error, and its time limit."""

    operation: str
    allowed_returncodes: tuple[int, ...] = (0,)
    timeout: float | None = None


def github_url(username: str, repository: str) -> str:
    return f"https://github.com/{username}/{repository}.git"


def initialize_repository(workspace, execute=run) -> Path:
    destination = _new_repository_path(Path(workspace))
    try:
        # The repository format stays fixed whatever Git's defaults become (Git 3.0 plans SHA-256 and
        # reftable): project file import accepts only this layout, and GitHub has no SHA-256 repositories.
        _invoke(
            execute,
            ["git", "init", "--initial-branch=main", "--object-format=sha1", "--ref-format=files", str(destination)],
            ProcessOptions(env=GIT_ENV),
            _Step("local Git repository initialization"),
        )
        _configure_identity(GitRepo(destination, None, execute))
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return destination


def clone_repository(workspace: GitRepo, username, repository) -> Path:
    """Clone the GitHub repository into the new directory `repo` in the directory of `workspace`."""
    _validate_repository(username, repository)
    _validate_token(workspace.token)
    workspace = workspace.resolved()
    destination = _new_repository_path(workspace.path)
    try:
        _git(
            workspace,
            ["clone", github_url(username, repository), str(destination)],
            operation="GitHub repository clone",
        )
    except Exception:
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raise
    _configure_identity(replace(workspace, path=destination))
    return destination


def _new_repository_path(workspace: Path) -> Path:
    """The path of the new directory `repo` in `workspace`. Make `workspace` if it is not there."""
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise GitSyncError("could not prepare Git repository workspace") from None
    destination = workspace / "repo"
    if destination.exists():
        raise GitSyncError("Git repository workspace already exists")
    return destination


def verify_repository_access(username, repository, token, execute=run) -> None:
    _validate_repository(username, repository)
    _validate_token(token)
    view = ["gh", "repo", "view", f"{username}/{repository}", "--json", "visibility,viewerPermission"]
    result = _invoke(
        execute,
        [*view, "--jq", '.visibility+" "+.viewerPermission'],
        ProcessOptions(env=_environment(token)),
        _Step("GitHub repository access check", timeout=REMOTE_TIMEOUT),
    )
    if tuple((result.stdout or "").split()) not in _WRITE_ACCESS:
        raise GitSyncError("Das GitHub-Repository muss privat sein und Schreibzugriff erlauben.")


def commit_changes(repo: GitRepo, message, *, push: bool) -> str:
    fetch_error, behind = None, False
    if push:
        _validate_token(repo.token)
        fetch_error, behind = _fetch_before_push(repo)
    committed = _commit_all(repo, message)
    if fetch_error is not None:
        saved = "changes were committed locally" if committed else "local commits were retained"
        raise GitSyncError(f"{fetch_error}; {saved}")
    if behind:
        # Studio never merges: the commit waits until the administrator rebases it or takes GitHub's state.
        raise GitBehindError(
            "Lokal gespeichert. GitHub enthält neuere Commits; der Push wartet, bis du unter Packages nachziehst "
            "oder den GitHub-Stand übernimmst."
        )
    if push:
        _git(repo, ["push", "origin", "HEAD"], operation="Git push")
    commit = (_git(repo, ["rev-parse", "HEAD"], operation="Git HEAD lookup").stdout or "").strip()
    if not commit:
        raise GitSyncError("Git HEAD lookup returned no commit")
    return commit


def _fetch_before_push(repo: GitRepo) -> tuple[GitSyncError | None, bool]:
    """Fetch `origin`. Give the error or `None`, and `True` if the fetch has no error and HEAD is behind `origin`."""
    try:
        _git(repo, ["fetch", "origin"], operation="Git fetch")
    except GitSyncError as exc:
        return exc, False
    return None, bool(_status(repo, remote=True).behind)


def _commit_all(repo: GitRepo, message) -> bool:
    """Stage all files. If they changed, make a new commit and give `True`."""
    _git(repo, ["add", "--all"], operation="Git staging")
    changed = _git(
        repo, ["diff", "--cached", "--quiet", "--exit-code"], operation="Git change check", allowed_returncodes=(0, 1)
    )
    committed = changed.returncode == 1
    if committed:
        _git(repo, ["commit", "--file=-"], operation="Git commit", input_text=message)
    return committed


def commit_release(repo: GitRepo, message) -> str:
    _git(repo, ["-c", "core.hooksPath=/dev/null", "add", "--all"], operation="Git release staging")
    tree = _git(repo, ["write-tree"], operation="Git release tree").stdout.strip()
    commit = commit_changes(repo, message, push=False)
    actual = _git(repo, ["rev-parse", f"{commit}^{{tree}}"], operation="Git release tree check").stdout.strip()
    dirty = _git(repo, ["status", "--porcelain"], operation="Git release worktree check").stdout.strip()
    if actual != tree or dirty:
        raise GitSyncError("Git hooks changed the reviewed release; commit their changes before planning")
    return commit


def fetch_status(repo: GitRepo, *, timeout: float = REMOTE_TIMEOUT) -> GitStatus:
    _validate_token(repo.token)
    rejected = _fetch(repo, timeout)
    return replace(_status(repo, remote=True), tags_rejected=rejected)


def _fetch(repo: GitRepo, timeout: float = REMOTE_TIMEOUT) -> bool:
    """Fetch branch and tags; True when Git refused to overwrite a local tag.

    Git exits 1 for a rejected ref update (a release tag rewritten on GitHub) and still updates the
    branch, new tags and pruning. Such a rewrite must not block status, sync or the next release:
    releases stay bound to the catalog, and authority checks still reject the rewritten tag. Tags are
    never pruned: a release tag deleted on GitHub stays local, so the installed release keeps working.
    """
    fetched = _git(
        repo,
        ["fetch", "--prune", "--tags", "origin"],
        operation="Git fetch",
        allowed_returncodes=(0, 1),
        timeout=timeout,
    )
    return fetched.returncode == 1


def local_status(repo: GitRepo, *, remote: bool) -> GitStatus:
    if remote:
        _validate_token(repo.token)
    return _status(repo, remote=remote)


def changed_files(repo: GitRepo, pathspec, *, base_ref=None) -> tuple[str, ...]:
    status = _git(repo, ["status", "--porcelain", "--", pathspec], operation="Git worktree status")
    changed = {line[3:].strip() for line in _lines(status) if line.strip()}
    if base_ref is not None:
        base_ref = base_ref or _empty_tree(repo)
        committed = _git(repo, ["diff", "--name-only", base_ref, "--", pathspec], operation="Git unreleased changes")
        changed.update(line.strip() for line in _lines(committed) if line.strip())
    return tuple(sorted(changed))


def tag_dates(repo: GitRepo, pattern) -> dict[str, str]:
    completed = _git(
        repo,
        ["for-each-ref", f"refs/tags/{pattern}", "--format=%(refname:short)%09%(creatordate:iso-strict)"],
        operation="Git tag dates",
    )
    return dict(line.split("\t", 1) for line in _lines(completed) if "\t" in line)


def tag_commits(repo: GitRepo, prefix) -> dict[str, str]:
    """Local tags below a ref prefix (for example vpsmith/) with their peeled commit ids."""
    completed = _git(
        repo,
        ["for-each-ref", f"refs/tags/{prefix}", "--format=%(refname:short)%09%(objectname)%09%(*objectname)"],
        operation="Git tag commits",
    )
    commits = {}
    for line in _lines(completed):
        fields = line.split("\t")
        commit = (fields[2] or fields[1]).lower() if len(fields) == 3 else ""
        if not _OBJECT_ID.fullmatch(commit):
            raise GitSyncError("Git tag lookup returned invalid output")
        commits[fields[0]] = commit
    return commits


def synchronize(repo: GitRepo) -> GitStatus:
    _validate_token(repo.token)
    rejected = _fetch(repo)
    status = _status(repo, remote=True)
    if status.ahead and status.behind:
        raise GitSyncError(
            "Lokaler und GitHub-Stand weichen ab. Ziehe deine Commits unter Packages nach oder übernimm den GitHub-Stand."
        )
    if status.behind:
        _git(repo, ["pull", "--ff-only", "origin", status.branch], operation="Git fast-forward pull")
    return replace(_status(repo, remote=True), tags_rejected=rejected)


def rebase_onto_origin(repo: GitRepo) -> GitStatus:
    """Set the local commits GitHub lacks on top of its branch and push them; a real conflict changes nothing.

    Studio never merges on its own: the administrator asks for this. The rebase runs in a throwaway
    checkout without hooks, refuses release tags on unpublished commits (tags are never rewritten) and
    moves the working repository with ``reset --keep`` only once it succeeded.
    """
    repo, status = _clean_remote_status(repo)
    if status.behind:
        with _scratch_checkout(repo, "HEAD", operation="Git rebase") as work:
            rebased = _git(
                work,
                ["-c", "core.hooksPath=/dev/null", "rebase", f"origin/{status.branch}"],
                operation="Git rebase",
                allowed_returncodes=(0, 1),
            )
            if rebased.returncode:  # removing the checkout discards the stopped rebase
                conflicts = _git(work, ["diff", "--name-only", "--diff-filter=U"], operation="Git conflicts")
                raise GitConflictError(tuple((conflicts.stdout or "").split()))
            rebased_head = head_commit(work)
        _git(repo, ["reset", "--keep", rebased_head], operation="Git rebase update")
    if status.ahead:
        _git(repo, ["push", "origin", "HEAD"], operation="Git push")
    return _status(repo, remote=True)


def adopt_origin(repo: GitRepo) -> GitStatus:
    """Take GitHub's branch and drop the local commits it lacks; callers offer them as a patch first."""
    repo, status = _clean_remote_status(repo)
    _git(repo, ["reset", "--keep", f"origin/{status.branch}"], operation="Git GitHub state")
    return _status(repo, remote=True)


def unpublished_patch(repo: GitRepo) -> str:
    """The local commits GitHub lacked at the last fetch, as one mbox patch; it needs no network."""
    status = _status(repo, remote=True)
    patch = _git(repo, ["format-patch", "--stdout", f"origin/{status.branch}..HEAD"], operation="Git patch")
    return patch.stdout or ""


def _clean_remote_status(repo: GitRepo) -> tuple[GitRepo, GitStatus]:
    """Fetch, then require saved files and no release tag on a commit GitHub lacks."""
    _validate_token(repo.token)
    repo = repo.resolved()
    _fetch(repo)
    status = _status(repo, remote=True)
    if status.dirty:
        raise GitSyncError("Speichere zuerst alle Dateien.")
    tagged = _git(
        repo,
        ["tag", "--list", "vpsmith/*", "--merged", "HEAD", "--no-merged", f"origin/{status.branch}"],
        operation="Git release tag check",
    ).stdout.split()
    if tagged:
        raise GitSyncError(
            f"Der Freigabe-Tag {tagged[0]} hängt an einem Commit, der nicht auf GitHub ist; nichts geändert."
        )
    return repo, status


def list_tags(repo: GitRepo, pattern) -> tuple[str, ...]:
    completed = _git(repo, ["tag", "--list", pattern, "--sort=version:refname"], operation="Git tag lookup")
    return tuple(line for line in _lines(completed) if line)


def list_remote_tags(repo: GitRepo, pattern) -> tuple[str, ...]:
    completed = _git(repo, ["ls-remote", "--tags", "--refs", "origin", pattern], operation="Git remote tag lookup")
    tags = []
    for line in _lines(completed):
        fields = line.split()
        if len(fields) != 2 or not fields[1].startswith("refs/tags/"):
            raise GitSyncError("Git remote tag lookup returned invalid output")
        tags.append(fields[1].removeprefix("refs/tags/"))
    return tuple(sorted(tags))


def create_tag(repo: GitRepo, tag, *, push: bool, commit: str | None = None) -> None:
    if push:
        _validate_token(repo.token)
    remote = list_remote_tags(repo, f"refs/tags/{tag}") if push else ()
    local = list_tags(repo, tag)
    if tag in remote or tag in local:
        raise GitSyncError(f"Git release tag already exists: {tag}")
    _git(repo, ["tag", tag, *([commit] if commit else [])], operation="Git release tag")
    if push:
        try:
            _git(repo, ["push", "origin", tag], operation="Git release tag push")
        except GitSyncError:
            _git(repo, ["tag", "--delete", tag], operation="Git release tag cleanup")
            raise


RELEASE_WORKTREE_PREFIX = "vpsmith-release-worktree-"  # distinct from release materialization scratch


def discard_release_leftovers(repo: GitRepo) -> None:
    """Remove what an interrupted release left behind (checkout and ``.git/worktrees`` entry).

    A sealed or exported repository must keep the plain git init/clone layout that project file import accepts.
    Callers hold the project lock, so no release is running.
    """
    repo = repo.resolved()
    for leftover in repo.path.parent.glob(RELEASE_WORKTREE_PREFIX + "*"):
        shutil.rmtree(leftover, ignore_errors=True)
    if (repo.path / ".git" / "worktrees").exists():
        _git(repo, ["worktree", "prune"], operation="Git release checkout cleanup")


@contextmanager
def release_worktree(repo: GitRepo, commit, *, push: bool):
    """Build a release from a fixed commit, then fast-forward the clean working repository."""
    repo = repo.resolved()
    if push and fetch_status(repo).behind:
        raise GitSyncError("GitHub contains changes; synchronize before releasing")
    _check_release_source(repo, commit)
    with _scratch_checkout(repo, commit, operation="Git release") as work:
        yield work.path
        released = head_commit(work)
        _check_release_source(repo, commit)
        _git(repo, ["merge", "--ff-only", released], operation="Git release fast-forward")
        if push:
            _validate_token(repo.token)
            _git(repo, ["push", "origin", "HEAD"], operation="Git release push")


def _check_release_source(repo: GitRepo, commit) -> None:
    if head_commit(repo) != commit or _status(repo, remote=False).dirty:
        raise GitSyncError("project repository changed since the release plan")


@contextmanager
def _scratch_checkout(repo: GitRepo, commit, *, operation: str):
    """A detached checkout of ``commit`` beside the repository, made without hooks and always removed again."""
    discard_release_leftovers(repo)
    with tempfile.TemporaryDirectory(prefix=RELEASE_WORKTREE_PREFIX, dir=repo.path.parent) as temporary:
        work = Path(temporary) / "repo"
        _git(
            repo,
            ["-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(work), commit],
            operation=f"{operation} checkout",
        )
        try:
            yield replace(repo, path=work)
        finally:
            _git(repo, ["worktree", "remove", "--force", str(work)], operation=f"{operation} checkout cleanup")


def head_commit(repo: GitRepo) -> str | None:
    completed = _git(
        repo, ["rev-parse", "--verify", "--quiet", "HEAD"], operation="Git HEAD lookup", allowed_returncodes=(0, 1)
    )
    if completed.returncode == 1:
        return None
    commit = (completed.stdout or "").strip()
    if not _OBJECT_ID.fullmatch(commit):
        raise GitSyncError("Git HEAD lookup returned an invalid commit")
    return commit


def file_history(repo: GitRepo, relative_path, *, limit=50) -> tuple[FileRevision, ...]:
    path = _git_path(relative_path)
    if type(limit) is not int or not 1 <= limit <= _MAX_FILE_HISTORY:
        raise GitSyncError("invalid Git file history limit")
    head = head_commit(repo)
    if head is None:
        return ()
    completed = _git(
        repo,
        ["log", head, f"--max-count={limit}", "--diff-filter=AM", "--format=%H%x1f%cI%x1f%s%x1e", "--", path],
        operation="Git file history lookup",
    )
    records = (completed.stdout or "").split("\x1e")
    return tuple(_file_revision(record) for record in records if record.strip("\r\n"))


def _file_revision(record: str) -> FileRevision:
    fields = record.strip("\r\n").split("\x1f", 2)
    if len(fields) != 3 or not _OBJECT_ID.fullmatch(fields[0]):
        raise GitSyncError("Git file history returned invalid output")
    return FileRevision(fields[0].lower(), fields[1], fields[2])


def file_at_commit(repo: GitRepo, commit, relative_path) -> str:
    commit = _commit_id(commit)
    path = _git_path(relative_path)
    return _git(repo, ["show", f"{commit}:{path}"], operation="Git file content lookup").stdout or ""


def resolve_remote_tag(repo: GitRepo, tag) -> str:
    ref = f"refs/tags/{tag}"
    completed = _git(repo, ["ls-remote", "--tags", "--refs", "origin", ref], operation="Git release tag verification")
    lines = _lines(completed)
    if len(lines) != 1:
        raise GitSyncError(f"Git release tag is not published: {tag}")
    fields = lines[0].split()
    if fields[1:] != [ref] or not _OBJECT_ID.fullmatch(fields[0]):
        raise GitSyncError("Git release tag verification returned invalid output")
    remote_commit = fields[0].lower()
    _git(repo, ["fetch", "origin", f"{ref}:{ref}"], operation="Git release tag fetch")
    if resolve_local_tag(repo, tag) != remote_commit:
        raise GitSyncError(f"Git release tag differs from published tag: {tag}")
    return remote_commit


def resolve_local_tag(repo: GitRepo, tag) -> str:
    completed = _git(repo, ["rev-parse", "--verify", f"{tag}^{{commit}}"], operation="Git release commit lookup")
    commit = (completed.stdout or "").strip().lower()
    if not _OBJECT_ID.fullmatch(commit):
        raise GitSyncError("Git release commit lookup returned an invalid commit")
    return commit


def archive_tag(repo: GitRepo, tag, relative_path, destination) -> str:
    """Write the files of the local tag below `relative_path` to the tar file `destination`. Give the commit."""
    commit = resolve_local_tag(repo, tag)
    archive_commit(repo, commit, relative_path, destination)
    return commit


def archive_commit(repo: GitRepo, commit, relative_path, destination) -> None:
    arguments = ["archive", "--format=tar", f"--output={Path(destination)}", commit, relative_path]
    _git(repo, arguments, operation="Git release archive")


def verify_tree(repo: GitRepo, commit, relative_path, root) -> None:
    """Git export attributes must not change the bytes and modes reviewed by Studio."""
    expected = _tree_entries(repo, commit, relative_path)
    actual = {
        path.relative_to(root).as_posix() for path in Path(root).rglob("*") if path.is_symlink() or path.is_file()
    }
    if actual != set(expected):
        raise GitSyncError("Git export changed the reviewed release file set")
    for name, entry in expected.items():
        if not _exported_as(repo, Path(root) / name, entry):
            raise GitSyncError(f"Git export changed reviewed release content: {name}")


def _tree_entries(repo: GitRepo, commit, relative_path) -> dict[str, tuple[str, str]]:
    """The mode and the object id of each file of `commit` below `relative_path`."""
    result = _git(repo, ["ls-tree", "-rz", commit, "--", relative_path], operation="Git release files")
    entries = {}
    for entry in filter(None, result.stdout.split("\0")):
        metadata, name = entry.split("\t", 1)
        mode, kind, oid = metadata.split()
        if kind != "blob" or mode not in _TREE_MODES:
            raise GitSyncError("Git release contains an unsupported entry")
        entries[name] = (mode, oid)
    return entries


def _exported_as(repo: GitRepo, path: Path, entry: tuple[str, str]) -> bool:
    """Give `True` if the exported file has the mode and the object id of the tree entry."""
    mode, oid = entry
    if path.is_symlink():
        actual_mode, source, input_text = "120000", ["--stdin"], os.readlink(path)
    else:
        actual_mode = "100755" if path.stat().st_mode & 0o100 else "100644"
        source, input_text = ["--", str(path.resolve())], None
    hashed = _git(
        repo, ["hash-object", "--no-filters", *source], operation="Git release content check", input_text=input_text
    )
    return mode == actual_mode and hashed.stdout.strip() == oid


def diff_refs(repo: GitRepo, old_ref, new_ref, package_id) -> str:
    """The diff of a package between two refs. Without `old_ref`, the diff starts from the empty tree."""
    arguments = _diff_arguments(repo, old_ref, new_ref, f"packages/{package_id}")
    return _git(repo, arguments, operation="Git release diff").stdout or ""


def diff_file(repo: GitRepo, old_ref, new_ref, relative_path) -> str:
    """The diff of one file between two refs. Without `old_ref`, the diff starts from the empty tree."""
    arguments = _diff_arguments(repo, old_ref, new_ref, relative_path)
    return _git(repo, arguments, operation="Git file diff").stdout or ""


def _diff_arguments(repo: GitRepo, old_ref, new_ref, pathspec) -> list[str]:
    """The `git diff` arguments after a path check. Without `old_ref`, get the empty tree from `git hash-object`."""
    pathspec = _git_path(pathspec)
    if old_ref is None:
        old_ref = _empty_tree(repo)
    return ["diff", "--no-ext-diff", "--unified=3", old_ref, new_ref, "--", pathspec]


def _empty_tree(repo: GitRepo) -> str:
    empty = _git(repo, ["hash-object", "-t", "tree", "--stdin"], operation="Git empty tree lookup", input_text="")
    return (empty.stdout or "").strip()


def _commit_id(value) -> str:
    if not _matches(_OBJECT_ID, value):
        raise GitSyncError("invalid Git commit id")
    return value.lower()


def _git_path(value) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise GitSyncError("invalid Git path")
    if any(part in {"", ".", ".."} for part in value.split("/")):  # this also refuses "" and an absolute path
        raise GitSyncError("invalid Git path")
    return value


def _status(repo: GitRepo, *, remote: bool) -> GitStatus:
    result = _git(repo, ["status", "--porcelain=v2", "--branch"], operation="Git status")
    output = _StatusOutput(remote)
    for line in _lines(result):
        output.read(line)
    if not output.branch or output.branch == "(detached)":
        raise GitSyncError("Git repository is not on a valid named branch")
    ahead, behind = output.ahead, output.behind
    if output.needs_origin_counts:
        ahead, behind = _origin_counts(repo, output.branch)
    if ahead < 0 or behind < 0:
        raise GitSyncError("Git returned invalid branch divergence")
    return GitStatus(branch=output.branch, ahead=ahead, behind=behind, dirty=output.dirty)


@dataclass
class _StatusOutput:
    """The values that `_status` reads from the lines of `git status --porcelain=v2 --branch`."""

    remote: bool
    branch: str | None = None
    oid: str | None = None
    upstream: str | tuple | None = None  # (upstream, True) after a "branch.ab" line for it, only in remote mode
    ahead: int = 0
    behind: int = 0
    dirty: bool = False

    def read(self, line: str) -> None:
        if line.startswith("# branch.head "):
            self.branch = line.removeprefix("# branch.head ")
        elif line.startswith("# branch.oid "):
            self.oid = line.removeprefix("# branch.oid ")
        elif line.startswith("# branch.upstream "):
            self.upstream = line.removeprefix("# branch.upstream ")
        elif self.remote and line.startswith("# branch.ab "):
            self._read_counts(line.removeprefix("# branch.ab ").split())
        elif line and not line.startswith("# "):
            self.dirty = True

    def _read_counts(self, fields: list[str]) -> None:
        try:
            self.ahead, self.behind, self.upstream = (
                int(fields[0].removeprefix("+")),
                int(fields[1].removeprefix("-")),
                (self.upstream, True),
            )
        except (IndexError, ValueError):
            raise GitSyncError("Git returned invalid branch divergence") from None

    @property
    def needs_origin_counts(self) -> bool:
        """Give `True` for a remote status with a commit, but no "branch.ab" line for `origin/<branch>`."""
        if not self.remote or self.oid in {None, "(initial)"}:
            return False
        return self.upstream != (f"origin/{self.branch}", True)


def _origin_counts(repo: GitRepo, branch: str) -> tuple[int, int]:
    """The number of commits only in HEAD and the number only in `origin/<branch>`.

    Without that branch, all commits count as ahead.
    """
    comparison = _git(
        repo,
        ["rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"],
        operation="Git divergence check",
        allowed_returncodes=(0, 128),
    )
    if comparison.returncode == 0:
        return _parse_counts(comparison.stdout)
    count = _git(repo, ["rev-list", "--count", "HEAD"], operation="Git commit count")
    return _parse_single_count(count.stdout), 0


def _git(repo: GitRepo, arguments: list[str], *, input_text: str | None = None, **fields):
    """Start Git in the directory of `repo`. The other keywords make the `_Step` of the command.

    A command of `_REMOTE_COMMANDS` without a time limit gets `REMOTE_TIMEOUT`.
    """
    step = _Step(**fields)
    if step.timeout is None and arguments[0] in _REMOTE_COMMANDS:
        step = replace(step, timeout=REMOTE_TIMEOUT)
    credential = _GITHUB_CREDENTIAL if repo.token is not None else ()
    options = ProcessOptions(cwd=repo.path, env=_environment(repo.token), input_text=input_text)
    return _invoke(repo.execute, [*_GIT, *credential, *arguments], options, step)


def _invoke(execute, argv: list[str], options: ProcessOptions, step: _Step):
    try:
        completed = execute(argv, options=options, timeout=step.timeout)
    except OSError:
        raise GitSyncError(f"{step.operation} could not be started") from None
    except subprocess.TimeoutExpired:
        raise GitSyncError(f"{step.operation} did not finish within {step.timeout} s") from None
    if completed.returncode not in step.allowed_returncodes:
        raise GitSyncError(f"{step.operation} failed with exit code {completed.returncode}")
    return completed


def _environment(token: str | None) -> dict[str, str]:
    return GIT_ENV if token is None else {**GIT_ENV, "GH_TOKEN": token}


def _lines(completed) -> list[str]:
    return (completed.stdout or "").splitlines()


def _validate_repository(username, repository) -> None:
    if not _matches(_USERNAME, username) or "--" in username:
        raise GitSyncError("Ungültiger GitHub-Benutzername.")
    if not _matches(_REPOSITORY, repository) or repository in {".", ".."}:
        raise GitSyncError("Ungültiger Repository-Name.")


def _validate_token(token) -> None:
    if not _is_token(token):
        raise GitSyncError("Eine GitHub-PAT ist erforderlich.")


def _is_token(value) -> bool:
    return isinstance(value, str) and value != "" and "\x00" not in value


def _matches(pattern: re.Pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _configure_identity(repo: GitRepo) -> None:
    for key, value in (("user.name", "VPSmith Studio"), ("user.email", "vpsmith@localhost")):
        _git(repo, ["config", key, value], operation="Git identity configuration")


def _parse_counts(output: str | None) -> tuple[int, int]:
    try:
        ahead, behind = (int(count) for count in (output or "").split())
    except ValueError:
        raise GitSyncError("Git returned invalid branch divergence") from None
    return ahead, behind


def _parse_single_count(output: str | None) -> int:
    try:
        count = int((output or "").strip())
    except ValueError:
        raise GitSyncError("Git returned an invalid commit count") from None
    if count < 0:
        raise GitSyncError("Git returned an invalid commit count")
    return count
