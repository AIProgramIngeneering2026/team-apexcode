FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --create-home --uid 10001 notify
COPY pyproject.toml ./
COPY src/ ./src/
COPY alembic.ini ./
COPY migrations/ ./migrations/
RUN pip install --no-cache-dir ".[storage,api,adapters,postgres]"
USER notify
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn notify.main:create --factory --host 0.0.0.0 --port 8000 --no-access-log"]
