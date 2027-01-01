"""The type that marks a tool result as this adapter's own failure."""

from typing import Any


class ToolFailure(dict[str, Any]):
    """A tool result that reports a failure: a refused argument, a missing setting or a failed request.

    It is a plain mapping with an `error` key, so the client sees the same JSON as before. What
    makes it a failure is its type, not the key: a good reply from the Catalog API may carry an
    `error` key of its own (null, empty, or a field of the data) and is still a success.
    """
