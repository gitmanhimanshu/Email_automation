"""Titles and behaviour hints for the MCP tools.

Assistants use these to decide when to ask the user before a call, so a label
must describe the worst the tool can do. Labels are hints only: the real limits
live in rules.py and storage.py.
"""


def reads(title, web=False):
    """Changes nothing the user saved and sends nothing. `web`: contacts outside sites."""
    return {
        "title": title,
        "annotations": {
            "title": title,
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": web,
        },
    }


def writes(title, *, destructive, repeatable=True, web=False):
    """Changes something. `destructive`: sends, deletes or replaces with no undo."""
    return {
        "title": title,
        "annotations": {
            "title": title,
            "readOnlyHint": False,
            "destructiveHint": destructive,
            "idempotentHint": repeatable,
            "openWorldHint": web,
        },
    }
