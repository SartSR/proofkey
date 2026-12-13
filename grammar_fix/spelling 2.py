"""Find spelling errors in the UTF-16 coordinates used by AppKit and AX."""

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
