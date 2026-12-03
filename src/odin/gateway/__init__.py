"""Per-run LLM gateway (ADR-0016). ``server`` runs inside its own container; the Docker side that
starts and removes it lives in ``odin.sandbox.gateway``."""
