FROM python:3.14-slim-trixie AS packages
RUN pip install --no-cache-dir --target /participant mcp==2.3.0 httpx==0.29.0
FROM python:3.14-slim-trixie
COPY --from=packages /participant /participant
COPY --from=sdk aberration /participant/aberration
COPY participant.py rule.rs /participant/
USER 65534:65534
ENTRYPOINT ["python", "-B", "/participant/participant.py"]
