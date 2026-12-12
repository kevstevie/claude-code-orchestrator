"""Parse and format durations such as 1h30m, 45s or 2h5m10s."""

import re

_PART = re.compile(r"(\d+)([hms])")


def parse_duration(text):
    """Return the number of seconds in a duration such as 1h30m."""
    total = 0
    for number, unit in _PART.findall(text):
        if unit == "h":
            total += int(number) * 3600
        elif unit == "m":
            total += int(number) * 60
        else:
            total += int(number)
    return total


def format_duration(seconds):
    """Return the shortest form of a number of seconds, such as 1h30m."""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return "".join(parts)
