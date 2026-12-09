FROM debian:trixie-20261123-slim@sha256:ab3b3c8c5159eebfca4376430132d53c4d425f869c765ecbe47177a030da575d

LABEL org.opencontainers.image.title="H0 native compiler" \
      org.opencontainers.image.description="H0 v0.1.1 native toolchain for Linux x64" \
      org.opencontainers.image.source="https://github.com/h0lang/h0" \
      org.opencontainers.image.version="0.1.1-20261209-r4" \
      org.opencontainers.image.revision="1e06f5645d43384cc023d668a67312fc46a072d1"

COPY h0/ /opt/h0/
WORKDIR /work
USER 65532:65532
ENTRYPOINT ["/opt/h0/h0"]
