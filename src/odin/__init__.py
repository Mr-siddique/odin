"""Odin — autonomous GitHub issue-to-PR engineering system."""


def main() -> None:
    import uvicorn

    uvicorn.run("odin.main:create_app", factory=True, host="0.0.0.0", port=8000)
