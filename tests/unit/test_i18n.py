"""Each UI text has an English translation with the same placeholders, and `en.json` has no other texts."""

import ast
import re
import time
import unittest
from pathlib import Path

from jinja2 import Environment, nodes

from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS
from vpsmith.studio import i18n, texts
from vpsmith.studio.common import UNSEALED

STUDIO = Path(i18n.__file__).parent
SCRIPT_TEXT = re.compile(r'\b_\("([^"]+)"')
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _text_arguments(name, arguments):
    """The arguments of a call of `_` or `plural` that are UI texts."""
    return {"_": arguments[:1], "plural": arguments[1:3]}.get(name, [])


def python_texts():
    for path in STUDIO.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                for argument in _text_arguments(node.func.id, node.args):
                    if isinstance(argument, ast.Constant):
                        yield argument.value


def table_texts():
    """The texts that a view selects by a key."""
    yield from texts.OTHER_TITLES[1:]
    for table in (texts.OPERATIONS, texts.STATUSES, texts.TITLES, texts.STEPS, texts.STEP_HINTS, texts.NOTICES):
        for value in table.values():
            yield from [value] if isinstance(value, str) else value


def template_texts():
    environment = Environment()
    for path in (STUDIO / "templates").glob("*.html"):
        source = path.read_text(encoding="utf-8")
        yield from SCRIPT_TEXT.findall("".join(re.findall(r"<script>.*?</script>", source, re.S)))
        for call in environment.parse(source).find_all(nodes.Call):
            if isinstance(call.node, nodes.Name):
                for argument in _text_arguments(call.node.name, call.args):
                    if isinstance(argument, nodes.Const):
                        yield argument.value


def script_texts():
    for path in (STUDIO / "static").glob("*.js"):
        yield from SCRIPT_TEXT.findall(path.read_text(encoding="utf-8"))


def used_texts():
    return {*python_texts(), *table_texts(), *template_texts(), *script_texts()}


SOURCES = (STUDIO, STUDIO.parent / "platform")
# These messages are for the author of a package or name a damaged internal file. They stay English in each language,
# except the ones that have a text in `de.json`.
ENGLISH_ONLY = frozenset({"manifest.py", "model.py", "checks.py", "storage_settings.py", "state.py", "secrets.py"})
REPORTED = re.compile(r"(?<!Value)(?<!OS)(?<!Read)Error$|^SnapshotUnhealthy$|^Cancelled$")
# The functions that make an error from a message, with the position of the message in their arguments.
MESSAGE_AT = {"abort": 1, "_command": 1, "_execute": 1, "_generated": 1, "_read_json": 1, "finish_unstarted": 1}
MESSAGE_AT |= {"_refused": 0, "__init__": 0}
NEVER_SHOWN = frozenset({"target workflow failed"})  # the text of `WorkflowFailure`: a page shows its cause


def message_key(node):
    """The key of a message in `de.json`: the text, with `{0}`, `{1}` … in place of its values."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if not isinstance(node, ast.JoinedStr):
        return None
    numbers = iter(range(len(node.values)))
    return "".join(part.value if isinstance(part, ast.Constant) else f"{{{next(numbers)}}}" for part in node.values)


def _messages_of(call):
    """The arguments of a call that can be a message: of an exception, of a function in `MESSAGE_AT` and of a result."""
    name = getattr(call.func, "id", getattr(call.func, "attr", ""))
    at = 0 if REPORTED.search(name) else MESSAGE_AT.get(name)
    arguments = [] if at is None else call.args[at : at + 1]
    arguments += [keyword.value for keyword in call.keywords if keyword.arg in {"error", "warning"}]
    for argument in arguments:
        yield from (argument.body, argument.orelse) if isinstance(argument, ast.IfExp) else (argument,)


def source_nodes(skipped=frozenset()):
    """The syntax nodes of the views and of the platform."""
    for path in (path for folder in SOURCES for path in folder.glob("*.py") if path.name not in skipped):
        yield from ast.walk(ast.parse(path.read_text(encoding="utf-8")))


def platform_messages():
    """The messages that a page can show. A message of values only, for example "{0}; {1}", has nothing to translate."""
    calls = (node for node in source_nodes(ENGLISH_ONLY) if isinstance(node, ast.Call))
    found = {message_key(argument) for call in calls for argument in _messages_of(call)}
    shown = {*found, *BOOTSTRAP_HINTS.values(), UNSEALED} - NEVER_SHOWN
    return {text for text in shown if text and i18n.VALUE.sub("", text).strip("; ")}


class TranslationTests(unittest.TestCase):
    def test_en_json_has_exactly_the_texts_of_the_ui(self):
        used = used_texts()
        self.assertEqual(sorted(used - set(i18n.ENGLISH)), [], "texts without a translation")
        self.assertEqual(sorted(set(i18n.ENGLISH) - used), [], "translations that no page uses")

    def test_a_translation_keeps_the_placeholders(self):
        for german, english in i18n.ENGLISH.items():
            with self.subTest(text=german):
                self.assertTrue(english)
                self.assertEqual(set(PLACEHOLDER.findall(german)), set(PLACEHOLDER.findall(english)))

    def test_de_json_has_each_message_that_a_page_can_show(self):
        known, sources = set(i18n.GERMAN), {message_key(node) for node in source_nodes()}
        self.assertEqual(sorted(platform_messages() - known), [], "messages without a German text")
        self.assertEqual(sorted(known - sources), [], "German texts for messages that the code does not have")

    def test_a_german_message_keeps_the_values(self):
        for english, german in i18n.GERMAN.items():
            with self.subTest(text=english):
                self.assertTrue(german)
                self.assertEqual(sorted(i18n.VALUE.findall(english)), sorted(i18n.VALUE.findall(german)))

    def test_a_message_is_translated_with_the_messages_in_it(self):
        cases = {
            "Wrong password or damaged file.": "Falsches Passwort oder beschädigte Datei.",
            "A project named demo already exists.": "Ein Projekt namens demo gibt es schon.",
            "The backup of the current state failed, nothing was removed: backup.yml failed with exit code 2": (
                "Der aktuelle Stand ließ sich nicht sichern, es wurde nichts entfernt: "
                "backup.yml ist fehlgeschlagen (Exit-Code 2)."
            ),
            "Backup failed: n8n, core; backed up, but the restart or the check failed: t3code": (
                "Sicherung fehlgeschlagen: n8n, core; gesichert, aber Neustart oder Prüfung fehlgeschlagen: t3code"
            ),
            "Git fetch failed with exit code 128; changes were committed locally": (
                "Git fetch ist fehlgeschlagen (Exit-Code 128); die Änderungen sind lokal gespeichert"
            ),
            "restore.yml failed with exit code 2. n8n is stopped, and its paths can be partly deleted; restore again, "
            "it replaces them completely.": (
                "restore.yml ist fehlgeschlagen (Exit-Code 2). n8n ist gestoppt, und die Daten können teilweise "
                "gelöscht sein. Spiele die Sicherung erneut zurück, sie ersetzt alles."
            ),
            "The install during the restore of n8n failed: the data is already replaced, n8n may not run; restore again. "
            "The previous state is kept as a backup.": (
                "Die Installation beim Zurückspielen von n8n ist fehlgeschlagen: die Daten sind schon ersetzt, n8n läuft "
                "womöglich nicht. Spiele die Sicherung erneut zurück. Der bisherige Stand bleibt als Sicherung."
            ),
            "the text of a playbook; with a part": "the text of a playbook; with a part",
        }
        for english, german in cases.items():
            with self.subTest(text=english):
                self.assertEqual(i18n.translated(english), german)

    def test_the_output_of_a_playbook_stays_as_it_is(self):
        line = 'fatal: [managed]: FAILED! => {"msg": "podman failed with exit code 125"}'
        self.assertEqual(i18n.translated(line), line)
        long = "error: some. line of output " * 2000
        started = time.monotonic()
        self.assertEqual(i18n.translated(long), long)
        self.assertLess(time.monotonic() - started, 5)  # a page translates it while it holds the project lock

    def test_no_script_hides_the_translation(self):
        for path in (STUDIO / "static").glob("*.js"):
            self.assertNotIn("(_)", path.read_text(encoding="utf-8"))  # for example a caught error with this name


if __name__ == "__main__":
    unittest.main()
