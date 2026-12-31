FROM node:24-bookworm-slim AS binary
ARG CODEX_VERSION
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        arm64) arch=arm64; target=aarch64 ;; \
        amd64) arch=x64; target=x86_64 ;; \
        *) exit 1 ;; \
    esac && \
    archive=$(npm pack --loglevel=error --ignore-scripts "@openai/codex@${CODEX_VERSION}-linux-$arch") && \
    bin=package/vendor/$target-unknown-linux-musl/bin && \
    tar -xzf "$archive" --strip-components=4 "$bin/codex" "$bin/codex-code-mode-host"

FROM python:3.14-slim-trixie AS certs
FROM scratch
COPY --from=certs /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=binary --chmod=0755 /codex /codex-code-mode-host /bin/
COPY --chown=65534:65534 sol.toml /home/participant/.codex/config.toml
ENV HOME=/home/participant CODEX_HOME=/home/participant/.codex PATH=/bin TERM=xterm-256color
WORKDIR /empty
USER 65534:65534
ENTRYPOINT ["/bin/codex"]
