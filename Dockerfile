# Data services image (recorders, FYERS jobs, NSE pipeline). Read-only market data: no orders.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Asia/Kolkata LOG_JSON=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --extra data --extra broker --extra tracking
COPY engine ./engine
COPY config ./config
RUN uv sync --frozen --extra data --extra broker --extra tracking
ENV PATH="/opt/venv/bin:$PATH"
ENTRYPOINT ["python", "-m", "engine.data"]
