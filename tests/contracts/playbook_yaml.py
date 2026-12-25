"""Read package playbooks with the YAML tags Ansible adds."""

from pathlib import Path

import yaml


class PlaybookLoader(yaml.SafeLoader):
    pass


# ``!unsafe`` marks a string Ansible never templates; for these tests it is a plain string.
PlaybookLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def load_playbook(path: Path):
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=PlaybookLoader)
