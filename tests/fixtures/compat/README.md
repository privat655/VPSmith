# Compatibility fixtures

One directory per production version whose formats differ from all earlier ones, written by `generate.py`
from the clean release checkout of that version and never edited afterwards. Every later Studio must read
them (`tests/integration/test_compatibility.py`).

- `project-B2.vpsmith.age`: B2 export of the synthetic project `compat` (Local Git, a core and an app with
  releases, inputs of every type, user and generated secrets, SSH key, an operation in the history and a
  snapshot index entry). Test password: `vpsmith compatibility fixture`. No real project or secret is in it.
- `internal/<name>.tar.age`: the internal snapshot of the core, encrypted to the project's age identity.
- `expected.json`: what the version wrote, as the test compares it.

Write a new one with `PYTHONPATH=src python3 tests/fixtures/compat/generate.py <version>`.
