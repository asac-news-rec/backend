# 빌드 컨텍스트는 backend 저장소 루트입니다.
FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache --only-group ranking --no-install-project
COPY ranking/__init__.py ranking/build_news_rankings.py ./ranking/
RUN useradd --uid 10001 --create-home ranking
USER 10001
CMD ["python", "-m", "ranking.build_news_rankings", "--help"]
