"""Words for messages shown to people."""

# Verbs that do not simply take "ed", or that double their last letter.
_IRREGULAR = {
    "cancel": "cancelled",
    "send": "sent",
    "withdraw": "withdrawn",
    "undo": "undone",
    "submit": "submitted",
    "refer": "referred",
    "stop": "stopped",
    "reset": "reset",
    "set": "set",
}


def past(action: str) -> str:
    """The past tense of an action word: ``issue`` is "issued", never "issueed"."""
    verb = action.strip().lower()
    if verb in _IRREGULAR:
        return _IRREGULAR[verb]
    if verb.endswith("e"):
        return f"{verb}d"
    if len(verb) > 1 and verb.endswith("y") and verb[-2] not in "aeiou":
        return f"{verb[:-1]}ied"
    return f"{verb}ed"
