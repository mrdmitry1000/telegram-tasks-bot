# runtime бота + Mini App (один процесс: polling, uvicorn, reminders).
# Пользователя на VPS задаёт Compose (UID/GID tasks-bot), не USER в образе.
FROM python:3.12-slim-bookworm

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY app ./app

ARG TASKS_RELEASE_REVISION
ENV PYTHONUNBUFFERED=1 TASKS_RELEASE_REVISION=${TASKS_RELEASE_REVISION}

EXPOSE 8904
CMD ["python", "-m", "app"]
