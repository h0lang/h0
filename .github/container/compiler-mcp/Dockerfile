FROM python:3.11-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

ARG SOURCE_REVISION
ARG HELPER_SHA256
LABEL org.opencontainers.image.title="H0 compiler checking over MCP" \
      org.opencontainers.image.description="Optional Python/SDK stdio adapter to the host-native H0 frontend" \
      org.opencontainers.image.source="https://github.com/h0lang/h0" \
      org.opencontainers.image.version="mcp-0.2.0-20261209-r1" \
      org.opencontainers.image.revision="$SOURCE_REVISION" \
      io.h0.compiler-mcp.helper-sha256="$HELPER_SHA256"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.lock /opt/h0-mcp/requirements.lock
RUN python -m pip install --no-compile --only-binary=:all: --require-hashes -r /opt/h0-mcp/requirements.lock
COPY mcp-compiler.py /opt/h0-mcp/mcp-compiler.py
COPY h0/ /opt/h0/
RUN echo "569a72b7a4f0b21627e65046e581712e4b5a2cd2e6a4436dec6679be99d64cae  /opt/h0/bootstrap/seed/h0-linux-x64" | sha256sum -c - \
 && test -n "$HELPER_SHA256" \
 && echo "$HELPER_SHA256  /opt/h0-mcp/mcp-compiler.py" | sha256sum -c -
WORKDIR /opt/h0
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/python", "-B", "/opt/h0-mcp/mcp-compiler.py", "--compiler", "/opt/h0/bootstrap/seed/h0-linux-x64", "--toolchain-root", "/opt/h0", "--compiler-sha256", "569a72b7a4f0b21627e65046e581712e4b5a2cd2e6a4436dec6679be99d64cae"]
CMD []
