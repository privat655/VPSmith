import shutil
import subprocess
from pathlib import Path

from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository
from vpsmith.platform.releases import ReleaseSource, create_release, planned_release_version

EXAMPLE = Path(__file__).resolve().parents[2] / "packages-examples" / "n8n-podman"


def repository(tmp_path: Path) -> Path:
    repo = initialize_repository(tmp_path / "project")
    shutil.copytree(EXAMPLE, repo / "packages" / "n8n-podman")
    commit_changes(GitRepo(repo, None), "Adopt n8n\n", push=False)
    return repo


def test_foreign_nested_tags_never_block_release_planning(tmp_path):
    repo = repository(tmp_path)
    for tag in ("vpsmith/n8n-podman/1.0.0", "vpsmith/n8n-podman/x/y"):  # Studio never creates the second
        subprocess.run(["git", "-C", str(repo), "tag", tag], check=True)
    assert planned_release_version(ReleaseSource(GitRepo(repo, None), remote=False), "n8n-podman") == "1.0.1"


def test_invalid_draft_package_does_not_block_other_releases(tmp_path):
    repo = repository(tmp_path)
    (repo / "packages" / "draft").mkdir()
    (repo / "packages" / "draft" / "module.yaml").write_text("schema: 1\nid: draft\n", encoding="utf-8")
    commit_changes(GitRepo(repo, None), "Start a draft\n", push=False)
    _package, tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "n8n-podman")
    assert tag == "vpsmith/n8n-podman/1.0.0"
