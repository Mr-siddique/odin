# Odin's per-run LLM gateway (ADR-0016). Python's standard library only: Odin copies the gateway
# script (src/odin/gateway/server.py + src/odin/domain/pricing.py), its configuration and the
# Anthropic key into each container with `docker cp` before starting it; nothing is baked in.
#
# Odin builds this image itself (`docker build --pull -`, the Dockerfile on stdin, no build
# context) when ODIN_GATEWAY_IMAGE is missing locally and ODIN_GATEWAY_BUILD is true. Rebuild it to
# pick up Python/Debian security updates:
#   docker build --pull --no-cache -t odin-llm-gateway:py3.12-trixie - < src/odin/gateway/Dockerfile
#
# Contract with Odin: python3 (>= 3.11) on PATH with the system CA bundle, grep, and an
# unprivileged uid/gid matching ODIN_GATEWAY_UID/GID (default 10001).
FROM python:3.12-slim-trixie
RUN groupadd --gid 10001 odin-gateway \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin odin-gateway
USER 10001:10001
ENTRYPOINT ["python3", "-E", "-s", "-B", "/opt/odin-gateway/odin_gateway.py", "/run/odin-gateway/config.json"]
