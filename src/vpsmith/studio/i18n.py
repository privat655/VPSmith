"""The language of the UI. The templates and the views have the German texts, and `en.json` has the English ones.

The messages of the platform are English in the code, in the logs and in the history. `de.json` has their German texts,
and `translated` selects them when a page shows a message. The output of a playbook, the errors in a `module.yaml` and the
names in it are always English.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import g, has_request_context, request
from jinja2.filters import do_filesizeformat

LANGUAGES = ("de", "en")
COOKIE = "vpsmith_language"
ENGLISH = json.loads(Path(__file__).with_name("en.json").read_text(encoding="utf-8"))
GERMAN = json.loads(Path(__file__).with_name("de.json").read_text(encoding="utf-8"))
VALUE = re.compile(r"\{\d\}")
ANSIBLE_FAILURE = ("fatal:", "failed:")


@dataclass(frozen=True)
class _Message:
    """A message with values (`{0}`, `{1}` …)."""

    fixed: list[str]  # the text around the values
    german: str

    def translate(self, text: str) -> str | None:
        """The German text with the values from `text`, or None if `text` is a different message.

        A value can be a message too. It loses its period if the German text has one after it.
        """
        # The regular expression is very slow on a long text that is a different message.
        if not all(part in text for part in self.fixed):
            return None
        match = re.fullmatch("(.*?)".join(map(re.escape, self.fixed)), text, re.S)
        if match is None:
            return None
        values = (
            _german(value).removesuffix("." if f"{{{at}}}." in self.german else "")
            for at, value in enumerate(match.groups())
        )
        return self.german.format(*values)


# The message with the most text is first.
MESSAGES = sorted(
    (_Message(VALUE.split(key), german) for key, german in GERMAN.items() if VALUE.search(key)),
    key=lambda message: -len("".join(message.fixed)),
)


def language() -> str:
    """The language that the user chose, else the best match of the browser languages, else English."""
    if not has_request_context():
        return "de"
    if "language" not in g:
        chosen = request.cookies.get(COOKIE)
        g.language = chosen if chosen in LANGUAGES else request.accept_languages.best_match(LANGUAGES, "en")
    return g.language


def _(text: str, /, **values) -> str:
    """The German UI text in the language of the request, with its `{placeholders}` filled."""
    shown = ENGLISH.get(text, text) if language() == "en" else text
    return shown.format(**values) if values else shown


def translated(text: str | None) -> str | None:
    """A message of the platform in the language of the request.

    A text without a translation and the failure line of a playbook stay as they are.
    """
    if not text or language() != "de":
        return text
    return text if text.startswith(ANSIBLE_FAILURE) else _german(text)


def _german(text: str) -> str:
    """The German text of a message, or `text` if there is none. "; " can join two messages."""
    if text in GERMAN:
        return GERMAN[text]
    parts = text.split("; ")
    shown = [_german(part) for part in parts] if len(parts) > 1 else parts
    if all(new != old for new, old in zip(shown, parts, strict=True)):
        return "; ".join(shown).replace(".; ", "; ")
    return next(filter(None, (message.translate(text) for message in MESSAGES)), text)


def plural(count: int, one: str, many: str, /, **values) -> str:
    return _(one if count == 1 else many, count=count, **values)


def when(value) -> str:
    """An ISO time as part of a sentence: today and yesterday with the time, else the date with the time."""
    moment = _local(value)
    if moment is None:
        return str(value or "—")
    today = datetime.now().astimezone().date()
    clock = moment.strftime("%H:%M")
    if moment.date() == today:
        return _("heute um {time}", time=clock)
    if moment.date() == today - timedelta(days=1):
        return _("gestern um {time}", time=clock)
    return local_time(value)


def local_time(value) -> str:
    """An ISO time as the local date and minute."""
    moment = _local(value)
    if moment is None:
        return str(value or "—")
    return moment.strftime("%d.%m.%Y %H:%M" if language() == "de" else "%d %b %Y, %H:%M")


def _local(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment).astimezone()


def size(count: int) -> str:
    text = do_filesizeformat(count)
    return text.replace(".", ",") if language() == "de" else text
