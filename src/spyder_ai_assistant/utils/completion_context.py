"""Context selection and candidate scoring for inline code completion.

A completion prompt is stronger when it shows the model code from the other
open files that uses the same names as the code near the cursor. This module
picks those names, finds short matching excerpts in the other documents, and
gives each completion candidate a small deterministic score so that the best
of several candidates can be shown.
"""

from __future__ import annotations

import keyword
import os
import re
from dataclasses import dataclass


# An identifier as Python spells it: a letter or underscore, then word characters.
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Words too common to tell files apart; Python keywords are excluded as well.
_STOP_TERMS = {
    "self", "true", "false", "none", "return", "yield", "await",
    "import", "from", "class", "def", "pass", "break", "continue",
}


@dataclass(frozen=True)
class CompletionContextSnippet:
    """One relevant neighbor-file snippet for a completion prompt.

    Attributes
    ----------
    filename : str
        Base name of the file the excerpt comes from.
    excerpt : str
        A few lines around the best matching line.
    score : int
        How strongly the excerpt matches the terms near the cursor.
    matched_terms : tuple of str
        The terms found in the matching line.
    """

    filename: str
    excerpt: str
    score: int
    matched_terms: tuple[str, ...]


def extract_completion_terms(prefix, current_word="", max_terms=6):
    """Extract the most relevant identifier-like terms near the cursor.

    Parameters
    ----------
    prefix : str
        The document text before the cursor.
    current_word : str
        The partial word at the cursor; it is always the first term.
    max_terms : int
        How many terms to return at most.

    Returns
    -------
    list of str
        Distinct terms, the current word first, then the identifiers
        closest to the cursor.
    """
    # Terms in the order found, and their lower-case forms to skip repeats.
    ordered = []
    seen = set()

    def add(term):
        """Keep ``term`` when it is long enough, meaningful and new.

        Parameters
        ----------
        term : str
            A candidate identifier.
        """
        # Single characters carry no meaning across files.
        normalized = str(term or "").strip()
        if len(normalized) < 2:
            return
        lowered = normalized.lower()
        # Common words and keywords would match every Python file.
        if lowered in _STOP_TERMS or keyword.iskeyword(lowered):
            return
        # Case-insensitive repeats add nothing.
        if lowered in seen:
            return
        seen.add(lowered)
        ordered.append(normalized)

    # The word being typed matters most.
    add(current_word)
    # Then identifiers from the last 40 lines, nearest to the cursor first,
    # until enough terms are found.
    tail = "\n".join(prefix.splitlines()[-40:])
    for match in reversed(_IDENTIFIER_RE.findall(tail)):
        add(match)
        if len(ordered) >= max_terms:
            break
    return ordered[:max_terms]


def build_related_completion_snippets(filename, prefix, current_word,
                                      document_states, max_snippets=2,
                                      max_excerpt_chars=220):
    """Select small relevant snippets from other tracked documents.

    Parameters
    ----------
    filename : str
        Path of the document being completed; it is never its own neighbor.
    prefix : str
        The document text before the cursor.
    current_word : str
        The partial word at the cursor.
    document_states : dict
        Path to document state (an object with ``text``) or to plain text.
    max_snippets : int
        How many snippets to return at most.
    max_excerpt_chars : int
        Longest excerpt kept; longer ones are cut and end in "...".

    Returns
    -------
    list of CompletionContextSnippet
        The best snippet of each matching file, best score first.
    """
    # Without terms near the cursor there is nothing to look for.
    terms = extract_completion_terms(prefix, current_word=current_word)
    if not terms:
        return []

    current_filename = os.path.abspath(filename or "")
    rows = []
    for other_filename, state in (document_states or {}).items():
        # Skip unnamed documents and the document being completed.
        if not other_filename:
            continue
        if os.path.abspath(other_filename) == current_filename:
            continue

        # A state may be an object with ``text`` or the text itself.
        text = getattr(state, "text", state) or ""
        if not text:
            continue

        # Keep the best excerpt of this file, if any line matches.
        snippet = _best_snippet_for_terms(
            other_filename,
            str(text),
            terms,
            max_excerpt_chars=max_excerpt_chars,
        )
        if snippet is not None:
            rows.append(snippet)

    # Best score first; the file name breaks ties so the order is stable.
    rows.sort(key=lambda item: (-item.score, item.filename))
    return rows[:max_snippets]


def score_completion_candidate(text, current_word="", single_line=False,
                               related_terms=()):
    """Return a small deterministic score for one completion candidate.

    Parameters
    ----------
    text : str
        The candidate completion.
    current_word : str
        The partial word at the cursor.
    single_line : bool
        Whether a one-line completion was asked for.
    related_terms : iterable of str
        Terms near the cursor; a candidate that reuses them scores higher.

    Returns
    -------
    int
        Higher is better; an empty candidate scores -10000.
    """
    # An empty candidate is never chosen.
    stripped = str(text or "").strip()
    if not stripped:
        return -10_000

    # Start from a fixed base; penalize extra lines when one line was asked
    # for, and longer candidates a little (capped at 240 characters).
    score = 100
    newline_count = stripped.count("\n")
    if single_line and newline_count:
        score -= 30
    score -= min(len(stripped), 240) // 12

    # Reward a candidate that continues or reuses the word being typed.
    if current_word:
        if stripped.startswith(current_word):
            score += 12
        elif current_word in stripped:
            score += 6

    # Reward each nearby term the candidate reuses.
    matched_terms = 0
    lowered_text = stripped.lower()
    for term in related_terms or ():
        if term.lower() in lowered_text:
            matched_terms += 1
    score += matched_terms * 4

    # A candidate that starts by closing a bracket is often a fragment;
    # one that ends in a call is usually complete.
    if stripped[0] in ")]},":
        score -= 4
    if stripped.endswith("()"):
        score += 2

    return score


def _best_snippet_for_terms(filename, text, terms, max_excerpt_chars=220):
    """Return the highest-scoring excerpt from one neighbor document.

    Parameters
    ----------
    filename : str
        Path of the neighbor document.
    text : str
        Its full text.
    terms : list of str
        Terms near the cursor.
    max_excerpt_chars : int
        Longest excerpt kept.

    Returns
    -------
    CompletionContextSnippet or None
        The best excerpt, or None when no line contains a term.
    """
    basename = os.path.basename(filename or "")
    lines = str(text).splitlines()
    best = None

    for index, line in enumerate(lines):
        # Which terms occur in this line (case-insensitive); skip lines
        # without any.
        lowered = line.lower()
        matched_terms = tuple(
            term for term in terms if term.lower() in lowered
        )
        if not matched_terms:
            continue

        # One point per occurrence of each term, and a bonus when a term is
        # also in the file name (that file is likely about the term).
        score = sum(max(1, lowered.count(term.lower())) for term in matched_terms)
        if any(term.lower() in basename.lower() for term in matched_terms):
            score += 2

        # The excerpt is the line with one line before and two after, cut to
        # the length limit.
        start = max(0, index - 1)
        end = min(len(lines), index + 3)
        excerpt = "\n".join(lines[start:end]).strip()
        if len(excerpt) > max_excerpt_chars:
            excerpt = excerpt[: max_excerpt_chars - 1].rstrip() + "..."

        candidate = CompletionContextSnippet(
            filename=basename or filename,
            excerpt=excerpt,
            score=score,
            matched_terms=matched_terms,
        )
        # Keep the first line with the highest score.
        if best is None or candidate.score > best.score:
            best = candidate

    return best
