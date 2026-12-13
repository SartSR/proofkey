"""Find spelling errors in the UTF-16 coordinates used by AppKit and AX."""

import re
from collections.abc import Sequence

from AppKit import NSSpellChecker

from . import lang
from .core import assign_languages


def misspellings(text: str, languages: Sequence[str]) -> list[tuple[int, int]]:
    checker = NSSpellChecker.sharedSpellChecker()
    available = set(checker.availableLanguages())
    lines = text.splitlines(keepends=True)
    detected = assign_languages(text, lines, lang.detect, languages)
    ranges = []
    offset = 0
    for line, language in zip(lines, detected):
        size = len(line.encode("utf-16-le")) // 2
        if language in languages and language in available:
            start = 0
            while start < size:
                word, _ = checker.checkSpellingOfString_startingAt_language_wrap_inSpellDocumentWithTag_wordCount_(
                    line, start, language, False, 0, None)
                if not word.length or word.location < start or word.location + word.length > size:
                    break
                ranges.append((offset + word.location, word.length))
                start = word.location + word.length
        offset += size
    return ranges


def completed_text(text: str, caret: int) -> tuple[str, int, int]:
    """Omit the word being edited; return its UTF-16 position and omitted width."""
    raw = text.encode("utf-16-le")
    before = raw[:caret * 2].decode("utf-16-le")
    after = raw[caret * 2:].decode("utf-16-le")
    left = re.search(r"[\w’'\u0300-\u036f]+\Z", before)
    if left is None:
        return text, caret, 0
    right = re.match(r"[\w’'\u0300-\u036f]*", after)
    start = len(before[:left.start()].encode("utf-16-le")) // 2
    end = caret + len(right.group().encode("utf-16-le")) // 2
    return before[:left.start()] + " " + after[right.end():], start, end - start - 1
