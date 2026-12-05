FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY generator.py server.py ./
COPY static ./static

ENV ROADBOOK_PORT=8767 \
    ROADBOOK_BOOKS=/storage/路书

EXPOSE 8767
CMD ["python", "server.py"]
