"""Exact, compact duration labels for walltime requests."""


def format_minutes(minutes: int) -> str:
    days, remainder = divmod(minutes, 1440)
    hours, mins = divmod(remainder, 60)
    return "".join(
        f"{value}{unit}" for value, unit in ((days, "d"), (hours, "h"), (mins, "m")) if value
    ) or "0m"
