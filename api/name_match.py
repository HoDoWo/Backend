"""Does the holder of an IBAN match the name of the HoDoWo account? (Verification of Payee, test).

A seller can only be paid on an account in their own name, so whoever gets into
someone else's HoDoWo account cannot simply put their own IBAN there.

A real bank check (the EU "Verification of Payee") compares the name with the
one the bank has for that IBAN; this test version compares it with the name of
the account, with the same three answers:

    match         the same person ("José García López" = "jose garcia lopez" =
                  "García López, José" = "José García": a second surname or middle
                  name may be missing on one side)
    close_match   almost the same, e.g. a typo or an initial ("Jose Garcia Lopes",
                  "J. García"): refused, and the app suggests the account name
    no_match      someone else: refused
"""

from __future__ import annotations

import re
import unicodedata

MATCH = "match"
CLOSE_MATCH = "close_match"
NO_MATCH = "no_match"

# Joining words of names in the app's languages; they do not identify anybody.
PARTICLES = frozenset({"de", "del", "della", "di", "da", "dos", "das", "la", "las", "los", "le", "lo",
                       "y", "i", "e", "van", "von", "der", "den", "du", "dei", "degli"})
# Letters that may differ for two words to be a typo of each other, by word length.
def max_typos(length: int) -> int:
    return 0 if length < 4 else 1 if length < 8 else 2


def tokens(name: str) -> list[str]:
    """Lower case words without accents, punctuation or particles: "García-López, José" -> garcia lopez jose."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).lower()
    words = re.split(r"[^a-z0-9]+", text.replace("ß", "ss"))
    return [word for word in words if word and word not in PARTICLES]


def _contains(longer: list[str], shorter: list[str]) -> bool:
    remaining = list(longer)
    for word in shorter:
        if word not in remaining:
            return False
        remaining.remove(word)
    return True


def distance(a: str, b: str) -> int:
    """Levenshtein distance: letters to add, remove or change to turn [a] into [b]."""
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


def _close(word: str, other: str) -> bool:
    if len(word) == 1 or len(other) == 1:  # an initial
        return word[0] == other[0]
    return distance(word, other) <= max_typos(min(len(word), len(other)))


def _all_close(longer: list[str], shorter: list[str]) -> bool:
    remaining = list(longer)
    for word in shorter:
        found = next((other for other in remaining if _close(word, other)), None)
        if found is None:
            return False
        remaining.remove(found)
    return True


def compare(holder: str, account_name: str) -> str:
    """MATCH, CLOSE_MATCH or NO_MATCH between the IBAN holder and the account name."""
    a, b = tokens(holder), tokens(account_name)
    if not a or not b:
        return NO_MATCH
    shorter, longer = sorted((a, b), key=len)
    # At least a name and a surname must agree; one side may have more of them.
    if len(shorter) >= 2 and _contains(longer, shorter):
        return MATCH
    if _all_close(longer, shorter):
        return CLOSE_MATCH
    return NO_MATCH
