import contextlib
import copy
import hashlib
import io
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from vpsmith.platform.gitsync import GitRepo
from vpsmith.platform.releases import ReleaseRef, ReleaseSource, create_release, materialize_release

MAGIC = b"VPSMITH-FAKE-AGE-1\n"
PASSWORD = "correct horse battery staple"
FAKED_TOOLS = (["script"], ["age"], ["age-keygen"])
STUB_PLAYBOOK = "- hosts: managed\n  gather_facts: false\n  tasks: []\n"


class _AnsibleVarsLoader(yaml.SafeLoader):
    pass


def _construct_unsafe(loader, node):
    # As Ansible does: the tagged node is resolved again as if it were unquoted ("123" -> 123).
    resolved = copy.copy(node)
    resolved.tag = loader.resolve(type(node), node.value, (True, False))
    return loader.construct_object(resolved, deep=True)


_AnsibleVarsLoader.add_constructor("!unsafe", _construct_unsafe)


def ansible_vars(argv) -> dict:
    """Variables Studio passed to a stubbed ansible-playbook via @file."""
    values = {}
    for argument in argv:
        if str(argument).startswith("@"):
            values.update(yaml.load(Path(str(argument)[1:]).read_text(encoding="utf-8"), Loader=_AnsibleVarsLoader))
    return values


def _is_binary_decrypt(argv, kwargs):
    """True for the binary output of `age --decrypt` that `tools.stream` reads."""
    return argv[:1] == ["age"] and "--decrypt" in argv and not kwargs.get("text")


def _password_digest(kwargs):
    """The fake key of the password: the first line of the input of the process."""
    lines = (kwargs.get("input") or "").splitlines()
    secret = lines[0].encode() if lines else b""
    return hashlib.sha256(b"vpsmith-fake-age" + secret).hexdigest().encode()


class FakeAgeSubprocess:
    """Process-level fake for age and the PTY harness; real tools are used otherwise."""

    _real_run = staticmethod(subprocess.run)
    _real_popen = staticmethod(subprocess.Popen)

    def __init__(self):
        self._invoked = []

    def run(self, command, **kwargs):
        argv = [os.fspath(part) for part in command]
        self._invoked.append(argv)
        if argv[:1] == ["script"]:
            return self._script(argv, kwargs)
        if argv[:1] == ["age"]:
            return self._age(argv)
        if argv[:1] == ["age-keygen"]:
            return self._age_keygen(argv)
        return self._real_run(argv, **kwargs)

    def popen(self, command, **kwargs):
        argv = [os.fspath(part) for part in command]
        self._invoked.append(argv)
        if argv[:1] not in FAKED_TOOLS:
            return self._real_popen(argv, **kwargs)
        if _is_binary_decrypt(argv, kwargs):
            completed = self._age(argv, binary=True)
            return FakePopenProcess(completed.returncode, completed.stdout)
        completed = self.run(argv)
        return FakePopenProcess(completed.returncode, completed.stdout or "")

    def _script(self, argv, kwargs):
        command = argv[argv.index("-c") + 1]
        parts = command.split()
        if parts[:2] not in (["age", "-p"], ["age", "-d"]):
            raise AssertionError(f"unsupported script command in test: {command}")
        source, destination = Path(parts[-1]), Path(parts[parts.index("-o") + 1])
        if parts[1] == "-p":
            payload = source.read_bytes()
            destination.write_bytes(MAGIC + _password_digest(kwargs) + b"\n" + payload)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raw = source.read_bytes()
        if not raw.startswith(MAGIC):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="error: header mismatch\n")
        if raw[len(MAGIC) : len(MAGIC) + 64] != _password_digest(kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="error: no match\n")
        destination.write_bytes(raw[len(MAGIC) + 65 :])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def _age(self, argv, binary=False):
        if "--decrypt" in argv:
            raw = Path(argv[-1]).read_bytes()
            if not raw.startswith(MAGIC):
                return subprocess.CompletedProcess(
                    argv, 1, stdout=b"" if binary else "", stderr="error: header mismatch\n"
                )
            payload = raw[len(MAGIC) + 65 :]
            if "--output" in argv:
                Path(argv[argv.index("--output") + 1]).write_bytes(payload)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=payload if binary else payload.decode(), stderr="")
        if "--recipient" in argv or "-r" in argv:
            source = argv[-1]
            destination = argv[argv.index("--output") + 1]
            payload = Path(source).read_bytes()
            Path(destination).write_bytes(MAGIC + b"0" * 64 + b"\n" + payload)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unsupported age invocation in test: {argv}")

    def _age_keygen(self, argv):
        if "-y" in argv:
            identity = argv[argv.index("-y") + 1]
            digest = hashlib.sha256(Path(identity).read_bytes()).hexdigest()
            return subprocess.CompletedProcess(argv, 0, stdout=f"age1fake{digest[:56]}\n", stderr="")
        destination = argv[argv.index("-o") + 1]
        Path(destination).write_text("AGE-FAKE-IDENTITY-" + os.urandom(8).hex() + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class FakePopenProcess:
    def __init__(self, returncode, output):
        self.returncode = returncode
        self.stdout = io.BytesIO(output) if isinstance(output, bytes) else io.StringIO(output)

    def kill(self):
        pass

    def wait(self, timeout=None):
        return self.returncode


@contextlib.contextmanager
def fake_age_tools():
    fake = FakeAgeSubprocess()
    from unittest import mock

    import vpsmith.platform.tools as tools

    with mock.patch.object(tools.subprocess, "run", fake.run), mock.patch.object(tools.subprocess, "Popen", fake.popen):
        yield fake


class Absent(str):
    """A part that the text must not have."""


def plan_token(page):
    """The token of the signed plan on the page."""
    return re.search(r'name="plan_token" value="([^"]+)"', page)[1]


def local_release(project, repo, package_id):
    """Release the package in Local Git mode. Put its release files into the project. Give the released package."""
    package, tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), package_id)
    release = ReleaseRef(package_id, package.version, tag)
    return materialize_release(project, GitRepo(repo, None), release, authority="local")


def authorized_client(app):
    """A test client holding the Studio access cookie, as after opening the printed link."""
    client = app.test_client()
    client.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"  # the tests read the German UI
    for domain in ("localhost", "127.0.0.1", "::1", "vpsmith.localhost"):  # the test client scopes cookies by Host
        client.set_cookie("vpsmith_access", app.config["VPSMITH_ACCESS_KEY"], domain=domain)
    return client


class StudioTestBase(unittest.TestCase):
    """Boots a Studio app with a fake age so container flows run in every environment."""

    def build_app(self, config=None):
        from vpsmith.studio import create_app

        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        self._age = self.enterContext(fake_age_tools())
        app = create_app(data_dir=data_dir, config={"TESTING": True, **(config or {})})
        self.client = authorized_client(app)
        return app

    def post(self, path, /, **form):
        return self.client.post(path, data=form, headers={"Origin": "http://localhost"})

    def new_project(self, name, password=PASSWORD):
        """Send the form for a new project with the name and the password. Give the response."""
        return self.post(
            "/projects/new",
            name=name,
            password=password,
            password_confirm=password,
            password_loss="yes",
            _csrf=self.csrf(),
        )

    def events_of(self, response):
        """The event stream of an operation a POST started: Studio redirects to its live view."""
        self.assertEqual(response.status_code, 303, response.get_data(as_text=True))
        return response.headers["Location"] + "/events"

    def events(self, response):
        """The text of the stream at the URL that `events_of` gives."""
        return self.client.get(self.events_of(response)).text

    def assert_contains(self, text, *parts):
        """The text has each part, but no `Absent` part. The checks keep the sequence of the parts."""
        for part in parts:
            check = self.assertNotIn if isinstance(part, Absent) else self.assertIn
            check(part, text)

    def assert_page(self, path, *parts):
        """The page at the path has each part, but no `Absent` part."""
        self.assert_contains(self.client.get(path).text, *parts)

    def assert_response(self, response, status, *parts):
        """The response has the status code. Then its text has each part, but no `Absent` part."""
        self.assertEqual(response.status_code, status)
        self.assert_contains(response.text, *parts)

    def csrf(self, page="/"):
        body = self.client.get(page).get_data(as_text=True)
        marker = 'name="_csrf" value="'
        start = body.find(marker)
        self.assertGreaterEqual(start, 0, f"no CSRF token on {page}: {body[:400]}")
        start += len(marker)
        return body[start : body.find('"', start)]
