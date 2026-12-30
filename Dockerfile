FROM python:3.12-slim AS builder
WORKDIR /src
COPY anti_artex/ ./anti_artex/
COPY examples/lanport/ ./examples/lanport/
RUN python -m anti_artex.mirror_builder \
    --source-dir examples/lanport \
    --source-code examples/lanport \
    --openapi examples/lanport/openapi.json \
    --output /mirror

FROM python:3.12-slim
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=builder /src/anti_artex/ ./anti_artex/
COPY --from=builder /mirror/ /mirror/
RUN mkdir -p /mirror/state && chown -R 65532:65532 /mirror
USER 65532:65532
EXPOSE 8080
CMD ["python", "-m", "anti_artex.mirror_server", "--mirror", "/mirror", "--host", "0.0.0.0", "--port", "8080"]
