import os
import subprocess
import sys

from vpsmith.platform.gitsync import (
    GitRepo,
    _git,
    clone_repository,
    commit_changes,
    fetch_status,
    initialize_repository,
)

HELPER_KEYS = ("credential.helper", "credential.https://github.com.helper")


class GitStation:
    """Real Git with its own HOME, whose inherited helpers store each credential in a file.

    As the `execute` of Studio, it replaces only the network transport.
    """

    def __init__(self, home, token):
        self.home, self.token, self.authenticated = home, token, []
        self.stores = [home / name for name in ("global-store", "global-url-store", "local-store", "local-url-store")]
        binary = home / "bin"
        binary.mkdir()
        gh = binary / "gh"
        gh.write_text(f"""#!{sys.executable}
import os, sys
if sys.argv[1:] == ["auth", "git-credential", "get"]:
    print("username=synthetic")
    print("password=" + os.environ["GH_TOKEN"])
""")
        gh.chmod(0o700)
        self.env = {
            **os.environ,
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
            "GIT_CONFIG_COUNT": "0",
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.env.pop("GIT_CONFIG_PARAMETERS", None)
        for key, store in zip(HELPER_KEYS, self.stores[:2], strict=False):
            self.git(["config", "--global", "--add", key, f"store --file={store}"], home)

    def git(self, args, cwd, input=None, extra=None):
        completed = self.run(args, cwd, input, extra)
        completed.check_returncode()
        return completed

    def run(self, args, cwd, input, extra):
        env = {**self.env, **(extra or {})}
        return subprocess.run(["git", *args], cwd=cwd, env=env, input=input, text=True, capture_output=True)

    def __call__(self, argv, *, options, timeout=None):
        args = argv[1:]
        transport = next((name for name in ("clone", "fetch", "push") if name in args), None)
        if transport is None:
            return self.run(args, options.cwd, options.input_text, options.env)
        cwd = self.clone(argv) if transport == "clone" else options.cwd
        self.authenticate(args[: args.index(transport)], cwd, options.env)
        self.authenticated.append(transport)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def clone(self, argv):
        cwd = argv[-1]
        self.git(["init", "--initial-branch=main", cwd], self.home)
        self.git(["remote", "add", "origin", argv[-2]], cwd)
        for key, store in zip(HELPER_KEYS, self.stores[2:], strict=False):
            self.git(["config", "--local", "--add", key, f"store --file={store}"], cwd)
        return cwd

    def authenticate(self, prefix, cwd, env):
        """Real Git fills and approves the credentials of the transport."""
        credential = self.git([*prefix, "credential", "fill"], cwd, "protocol=https\nhost=github.com\n\n", env).stdout
        assert f"password={self.token}" in credential
        self.git([*prefix, "credential", "approve"], cwd, credential, env)
        assert not any(store.exists() for store in self.stores)


def test_clone_fetch_push_isolate_inherited_credential_stores(tmp_path):
    token = "synthetic-project-token"
    station = GitStation(tmp_path, token)
    repo = clone_repository(GitRepo(tmp_path / "project", token, station), "owner", "packages")
    (repo / "README").write_text("synthetic repository")
    commit_changes(GitRepo(repo, token, station), "initial", push=True)
    fetch_status(GitRepo(repo, token, station))
    assert set(station.authenticated) == {"clone", "fetch", "push"}
    assert token not in (repo / ".git/config").read_text()
    # The inherited storing helpers are functional, not inert test fixtures.
    approval = f"protocol=https\nhost=github.com\nusername=synthetic\npassword={token}\n\n"
    station.git(["credential", "approve"], repo, approval)
    assert all(token in store.read_text() for store in station.stores)


def test_station_git_configuration_never_applies(tmp_path, monkeypatch):
    station = tmp_path / "station.gitconfig"  # common developer settings that break or redirect Studio's Git
    station.write_text(
        '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n'
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n[core]\n\thooksPath = /nonexistent\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(station))
    repo = initialize_repository(tmp_path / "project")
    (repo / "README").write_text("synthetic repository")
    commit_changes(GitRepo(repo, None), "initial\n", push=False)
    url = _git(GitRepo(repo, None), ["ls-remote", "--get-url", "https://github.com/o/r.git"], operation="URL probe")
    assert url.stdout.strip() == "https://github.com/o/r.git"
