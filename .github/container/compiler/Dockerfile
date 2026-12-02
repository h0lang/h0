FROM debian:trixie-20261123-slim@sha256:ab3b3c8c5159eebfca4376430132d53c4d425f869c765ecbe47177a030da575d

LABEL org.opencontainers.image.title="H0 native compiler" \
      org.opencontainers.image.description="H0 v0.1.1 native toolchain for Linux x64" \
      org.opencontainers.image.source="https://github.com/h0lang/h0" \
      org.opencontainers.image.version="0.1.1-20261203-r2" \
      org.opencontainers.image.revision="136025592b5df40ff230b6775ff55b956821168d"

COPY h0/ /opt/h0/
WORKDIR /work
USER 65532:65532
ENTRYPOINT ["/opt/h0/h0"]
