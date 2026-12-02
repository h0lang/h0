FROM scratch
LABEL org.opencontainers.image.source="https://github.com/h0lang/h0" \
      org.opencontainers.image.description="Five standalone H0 tools for Linux amd64"
COPY usr/bin/ /usr/bin/
COPY usr/share/doc/h0-tools/ /usr/share/doc/h0-tools/
ENV PATH=/usr/bin
USER 65532:65532
CMD ["h0-jq", "--help"]
