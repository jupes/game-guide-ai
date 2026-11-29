"""Server-owned presentation instructions for an ordinary chat answer."""

from __future__ import annotations

from .models import ResponsePreferences

_VERBOSITY = {
    "default": "",
    "concise": "Answer directly and keep the explanation brief. Retain necessary caveats and citations.",
    "detailed": "Explain the reasoning and relevant exceptions when the available evidence supports them.",
}
_RULES_CITATIONS = {
    "default": "",
    "citation_forward": (
        "Put each existing numbered citation next to its first supported rules claim. "
        "Cite only the sources already provided."
    ),
}
_TONE = {
    "default": "",
    "warm": "Use a warm, approachable tone. Keep rules, spell facts, statistics, and citations precise.",
    "dramatic": "Use vivid language in illustrative prose. Keep rules, spell facts, statistics, and citations precise.",
}


def prompt_suffix(preferences: ResponsePreferences | None) -> str:
    """Use validated choices to select instructions without including client text."""
    if preferences is None:
        return ""
    # Structured stat blocks carry the same data in every presentation.
    fragments = (
        _VERBOSITY[preferences.verbosity],
        _RULES_CITATIONS[preferences.rules_citations],
        _TONE[preferences.tone],
    )
    selected = " ".join(fragment for fragment in fragments if fragment)
    if not selected:
        return ""
    return "\n\nPresentation preferences apply within the instructions above. " + selected
