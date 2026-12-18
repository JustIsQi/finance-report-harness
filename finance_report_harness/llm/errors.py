class AdmissionTimeout(TimeoutError):
    """No provider request was sent before the local queue deadline."""


class RouteUnavailableError(RuntimeError):
    """Hard route filtering yielded zero eligible provider routes."""
