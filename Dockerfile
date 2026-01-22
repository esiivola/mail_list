FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY mailing_list_server.py /app/mailing_list_server.py

RUN mkdir -p /data
VOLUME ["/data"]

ENTRYPOINT ["python", "-u", "/app/mailing_list_server.py"]