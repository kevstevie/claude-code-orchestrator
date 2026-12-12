"""Pull the final JSON object out of a model's free-form answer."""

from __future__ import annotations

import json
import re
from typing import Any

FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*?)```", re.DOTALL)
_DECODER = json.JSONDecoder()


def extract_last_json(text: str, required_key: str) -> dict[str, Any] | None:
    """Return the answer's final JSON object containing `required_key`, or None.

    When the answer has fenced code blocks, only the last one counts: if it does not decode, the
    answer is treated as unparseable rather than falling back to an earlier block (which may be an
    example the model quoted). Without fences, the last object in the text that decodes is used.
    Decoding uses raw_decode, so braces inside JSON strings are handled correctly.
    """
    blocks = FENCE_RE.findall(text)
    if blocks:
        return _decode_object(blocks[-1].strip(), required_key)
    position = text.rfind("{")
    while position != -1:
        value = _decode_at(text, position)
        if isinstance(value, dict) and required_key in value:
            return value
        position = text.rfind("{", 0, position)
    return None


def _decode_object(block: str, required_key: str) -> dict[str, Any] | None:
    start = block.find("{")
    if start == -1:
        return None
    value = _decode_at(block, start)
    if isinstance(value, dict) and required_key in value:
        return value
    return None


def _decode_at(text: str, position: int) -> Any:
    try:
        value, _ = _DECODER.raw_decode(text, position)
    except json.JSONDecodeError:
        return None
    return value
