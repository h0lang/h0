FROM scratch
LABEL org.opencontainers.image.source="https://github.com/h0lang/h0" \
      org.opencontainers.image.description="Five standalone H0 tools for Linux amd64"
COPY h0-tools/bin/ /usr/bin/
COPY h0-tools/licenses/ /usr/share/doc/h0-tools/licenses/
COPY h0-tools/manifest.json /usr/share/doc/h0-tools/manifest.json
ENV PATH=/usr/bin
USER 65532:65532
CMD ["h0-jq", "--help"]
