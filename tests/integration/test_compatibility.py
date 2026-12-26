"""Every later Studio reads what a production VPSmith version wrote.

Each directory in tests/fixtures/compat/ holds a B2 file, an internal snapshot and the expected content
exactly as one production version wrote them (generate.py there). Real age, git, tar and zstd read them;
a format change that forgets its upgrade step fails here.
"""

import json
import shutil
from pathlib import Path

import pytest

from vpsmith.platform.containers import ContainerStore
from vpsmith.platform.secrets import load_secrets
from vpsmith.platform.state import load_state
from vpsmith.platform.workspace import Workspace

COMPAT = Path(__file__).resolve().parents[1] / "fixtures" / "compat"
PASSWORD = "vpsmith compatibility fixture"
FIXTURES = sorted(path for path in COMPAT.iterdir() if (path / "expected.json").is_file())


def test_the_production_versions_have_fixtures():
    assert "1.0.0" in [fixture.name for fixture in FIXTURES]


def _secrets_in_use(workspace: Workspace) -> list[str]:
    """The secret ids of the installed packages. Raise `SecretsError` if the project has no value for one of them."""
    ids = []
    for ref in workspace.installed:
        package = workspace.observe(ref.id, ref.version)
        ids += load_secrets(workspace.path, ref.id, (spec.id for spec in package.secrets))
    return ids


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda fixture: fixture.name)
def test_a_project_of_a_production_version_opens_and_works(fixture, tmp_path):
    missing = [tool for tool in ("age", "age-keygen", "git", "tar", "zstd") if shutil.which(tool) is None]
    assert not missing, f"the compatibility test requires: {', '.join(missing)}"
    expected = json.loads((fixture / "expected.json").read_text())
    old = expected["state"]
    store = ContainerStore(tmp_path / "data")
    name = store.import_config_backup(fixture / "project-B2.vpsmith.age", PASSWORD)
    assert name == expected["project"]
    internal = store.backups_root / name / "internal"
    internal.mkdir(parents=True)
    for archive in (fixture / "internal").iterdir():
        shutil.copyfile(archive, internal / archive.name)

    opened = store.open(name, PASSWORD)
    state = load_state(opened.path)
    assert (state.project_name, state.source.to_dict()) == (old["project_name"], old["source"])
    assert (state.target.host, state.target.bootstrap_complete) == (old["target"]["host"], True)
    assert state.target.core.to_dict() == old["target"]["core"]
    assert [app.to_dict() for app in state.target.apps] == old["target"]["apps"]
    workspace = Workspace(opened.path, opened.backups)
    for ref in (state.target.core, *state.target.apps):  # module.yaml read from the immutable tags
        assert (
            workspace.release(ref.id, ref.version, ref.release_tag).release_commit
            == expected["releases"][ref.release_tag]
        )
    assert sorted(_secrets_in_use(workspace)) == expected["secrets"]
    history = (opened.path / "history" / "operations.jsonl").read_text().splitlines()
    assert len(history) == expected["history"]

    backups = workspace.backups(with_target=False)
    [entry] = backups.snapshots()
    assert (entry.name, entry.info.package_id) == (expected["snapshot"], state.target.core.id)
    plan = backups.plan_restore(backups.snapshot(entry.name))  # decrypts its manifest, checks it against the tag
    assert plan.replace_paths == tuple(plan.package.persistent_paths)

    store.close()  # sealed in the current format, the project still opens and exports
    reopened = store.open(name, PASSWORD)
    assert reopened.migrated_from is None
    assert load_state(reopened.path).target == state.target
    exported = tmp_path / "again-B2.vpsmith.age"
    with store.export_config_backup() as handle:
        exported.write_bytes(handle.read())
    assert ContainerStore(tmp_path / "second").import_config_backup(exported, PASSWORD) == name
