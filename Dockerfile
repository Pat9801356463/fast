FROM python:3.12-slim
WORKDIR /app
COPY requirements-agent.txt requirements.txt ./
RUN pip install --no-cache-dir -r requirements-agent.txt
COPY . .
RUN useradd --create-home appuser
USER appuser
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
