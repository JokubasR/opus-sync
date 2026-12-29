FROM python:3.13-slim AS base
ENV CACHE_DIR=/data PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip check
COPY entrypoint.sh ./
RUN chmod 755 entrypoint.sh
COPY opus_sync.py authorize.py ./
COPY opus/ ./opus/
ENTRYPOINT ["./entrypoint.sh"]

FROM base AS tests
COPY requirements-dev.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests/ ./tests/
CMD ["test"]

FROM base AS runtime
VOLUME /data
