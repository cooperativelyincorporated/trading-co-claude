# Fleet Commons image. Build from the repo root:
#   docker build -f deploy/commons/Dockerfile -t fleet-commons .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --system --uid 10002 --home /app commons
WORKDIR /app
COPY pyproject.toml README.md ./
COPY commons ./commons
RUN pip install --no-cache-dir . && mkdir -p /data && chown commons /data
USER commons
ENV CM_DATABASE=/data/commons.db
EXPOSE 8940
CMD ["python", "-m", "commons", "serve", "--host", "0.0.0.0", "--port", "8940"]
