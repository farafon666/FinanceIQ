"""The status shown by import preview and history."""

from typing import Literal, cast

INTERRUPTED_ERROR_CODE = "parse_interrupted"

type PreviewStatus = Literal[
    "processing", "preview", "rejected", "expired", "abandoned", "accepted"
]


def effective_attempt_status(status: str, *, expired: bool) -> PreviewStatus:
    if expired and status in ("processing", "preview", "rejected"):
        return "expired"
    return cast("PreviewStatus", status)
