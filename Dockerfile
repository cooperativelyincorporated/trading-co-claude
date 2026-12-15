FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 --home /app tradingco
WORKDIR /app
COPY pyproject.toml README.md ./
COPY tradingco ./tradingco
RUN pip install --no-cache-dir . && mkdir -p /data && chown tradingco /data
USER tradingco
ENV TC_DATABASE_URL=sqlite:////data/tradingco.db
EXPOSE 8930
CMD ["python", "-m", "tradingco", "serve", "--host", "0.0.0.0", "--port", "8930"]
