"""Errors the user caused and can fix (bad input, wrong state), shown to them as is.

The API answers these with 400 and the message. Any other exception is a bug: it is
logged with a traceback and the user sees a 500 with an error id (api/main.py).
UserError subclasses ValueError so older ``except ValueError`` callers still catch it.
"""


class UserError(ValueError):
    """A problem the user can fix; the message says how."""
