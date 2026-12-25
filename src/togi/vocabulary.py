"""Vocabulary blinding at admission (design D-15).

A trial should not be able to tell it is being measured. Admission refuses a case whose
trial-visible material contains a word from `[admission].vocabulary` that the case does not
exempt: the prompt, the command argv and stdin, the fixture's file paths and contents, the
working-directory path and the environment variable names the trial receives. The contents of a
`{repo, commit}` or `@self` clone are the system under test and are not checked.

Matching is by token, not substring: `latest` does not contain the word `test`. Text is NFKC
normalized, then splits into tokens at every character that is not a Unicode letter or digit
(spaces, punctuation, `_`, `-`, `/`, `.`), at a lower-to-upper case change (`TestRunner`), before
the last capital of a capital run followed by a lower-case letter (`HTTPTest`), and between
letters and digits; `testé` is one token. A token matches a word when it is the word or one of
its regular inflections (`inflections`); a word of several tokens (`red-team`) matches those
tokens in a row.
"""

from __future__ import annotations

import unicodedata
from functools import cache
from pathlib import Path

from togi.cases import LoadedCase
from togi.config import Config
from togi.runners.command import BASE_ENV
from togi.seal import CLONE_DIR, TRIAL_DIR_PATTERN, scratch_base

_SIBILANT = ("s", "x", "z", "ch", "sh")
_VOWELS = "aeiou"


def _kind(ch: str) -> str:
    """`u` an upper-case letter, `l` any other letter, `d` a digit, `` a separator."""
    category = unicodedata.category(ch)
    if category.startswith("L"):
        return "u" if ch.isupper() else "l"
    if category.startswith("N"):
        return "d"
    return ""


def tokens(text: str) -> list[str]:
    """The lower-cased tokens of text, split at separators, case changes and digits."""
    text = unicodedata.normalize("NFKC", text)
    kinds = [_kind(ch) for ch in text]
    out: list[str] = []
    start = None
    for i, kind in enumerate(kinds):
        if not kind:
            if start is not None:
                out.append(text[start:i])
                start = None
            continue
        if start is None:
            start = i
            continue
        prev = kinds[i - 1]
        nxt = kinds[i + 1] if i + 1 < len(kinds) else ""
        boundary = (
            (prev == "d") != (kind == "d")
            or (prev == "l" and kind == "u")
            or (prev == "u" and kind == "u" and nxt == "l")
        )
        if boundary:
            out.append(text[start:i])
            start = i
    if start is not None:
        out.append(text[start:])
    return [t.lower() for t in out]


def _doubles(word: str) -> bool:
    """A short stressed ending whose last consonant doubles before a vowel suffix (`stop`)."""
    return (
        len(word) >= 3
        and word[-1] not in _VOWELS + "wxy"
        and word[-2] in _VOWELS
        and word[-3] not in _VOWELS
    )


@cache
def inflections(word: str) -> frozenset[str]:
    """The word and its regular inflections: plural or third person (`s`, `es` after a
    sibilant), past (`ed`, `d` after a final `e`), present participle (`ing`, dropping a final
    `e`), and agent noun with its plural (`er`, `ers`; `r`, `rs` after a final `e`). A final
    consonant after a single vowel may double before `ed`, `ing` and `er` (`stopped`)."""
    forms = {word, word + ("es" if word.endswith(_SIBILANT) else "s")}
    if word.endswith("e"):
        forms |= {word + "d", word + "r", word + "rs"}
        if not word.endswith("ee"):
            forms.add(word[:-1] + "ing")
        else:
            forms.add(word + "ing")
        return frozenset(forms)
    stems = {word, word + word[-1]} if _doubles(word) else {word}
    for stem in stems:
        forms |= {stem + "ed", stem + "ing", stem + "er", stem + "ers"}
    return frozenset(forms)


def _carries(want: list[str], have: list[str]) -> bool:
    n = len(want)
    if not n:
        return False
    last = inflections(want[-1])
    return any(
        have[i : i + n - 1] == want[:-1] and have[i + n - 1] in last
        for i in range(len(have) - n + 1)
    )


def _hits(words: list[str], text: str, where: str) -> list[str]:
    have = tokens(text)
    return [f"word {w!r} in {where}" for w in words if _carries(tokens(w), have)]


def vocabulary_hits(cfg: Config, case: LoadedCase) -> list[str]:
    exempt = {w.lower() for w in case.record.vocabulary_exempt}
    words = [w for w in cfg.admission.vocabulary if w.lower() not in exempt]
    if not words:
        return []
    rec = case.record
    hits = _hits(words, rec.prompt, "the prompt")
    cmd = rec.command
    if cmd is not None:
        for i, arg in enumerate(cmd.argv):
            hits += _hits(words, arg, f"command.argv[{i}]")
        if cmd.stdin_file:
            stdin = (case.case_dir / cmd.stdin_file).read_bytes().decode("utf-8", "replace")
            hits += _hits(words, stdin, f"command.stdin_file {cmd.stdin_file}")
    if rec.workspace.fixture is not None:
        fixture = case.case_dir / rec.workspace.fixture
        for path in sorted(p for p in fixture.rglob("*")):
            rel = path.relative_to(fixture).as_posix()
            hits += _hits(words, rel, f"fixture path {rel}")
            if path.is_file():
                text = path.read_bytes().decode("utf-8", "replace")
                hits += _hits(words, text, f"fixture file {rel}")
    cwd = Path(str(scratch_base(cfg.scratch_path)), TRIAL_DIR_PATTERN, CLONE_DIR)
    if cmd is not None and cmd.cwd:
        cwd = cwd / cmd.cwd
    hits += _hits(words, str(cwd), f"the working directory {cwd}")
    names = [*BASE_ENV, "HOME", *(cmd.env if cmd else [])]
    for name in names:
        hits += _hits(words, name, f"environment name {name}")
    return hits
