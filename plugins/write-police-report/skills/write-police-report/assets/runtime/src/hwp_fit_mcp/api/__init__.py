"""FastAPI backend for the hwp-pretext interactive editor."""

__all__ = ["create_app"]


def __getattr__(name: str):
    if name == "create_app":
        from hwp_fit_mcp.api.app import create_app

        return create_app
    raise AttributeError(name)
