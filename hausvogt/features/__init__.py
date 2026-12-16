"""Feature modules for Hausvogt's scheduled and interactive workflows."""


def delivered(result: object) -> bool:
    """Return True unless a transport send explicitly returned False."""
    return result is not False
