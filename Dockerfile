FROM python:3.12-slim
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY anti_artex/ ./anti_artex/
RUN mkdir -p /state /control && chown 65532:65532 /state /control
USER 65532:65532
EXPOSE 8080
CMD ["python", "-m", "anti_artex.mirror_server", "--mirror", "/bundle", "--state-dir", "/state", "--control-dir", "/control", "--require-bundle", "--host", "0.0.0.0", "--port", "8080"]
