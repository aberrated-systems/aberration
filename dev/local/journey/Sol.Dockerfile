FROM python:3.14-slim-trixie AS certs
FROM scratch
COPY --from=certs /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=binary --chmod=0755 /codex /codex-code-mode-host /bin/
COPY --chown=65534:65534 sol.toml /home/participant/.codex/config.toml
ENV HOME=/home/participant CODEX_HOME=/home/participant/.codex PATH=/bin TERM=xterm-256color
WORKDIR /empty
USER 65534:65534
ENTRYPOINT ["/bin/codex"]
