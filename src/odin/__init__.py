"""Odin — autonomous GitHub issue-to-PR engineering system."""


def main() -> None:
    import uvicorn

    from odin.config import get_settings

    settings = get_settings()
    uvicorn.run("odin.main:create_app", factory=True, host=settings.api_host, port=settings.api_port)
