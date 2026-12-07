FROM python:3.15-alpine
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && adduser -D -H -u 1000 arr
COPY triage.py bot.py /app/
WORKDIR /app
# The root filesystem is mounted read-only in compose, so skip .pyc writes.
ENV PYTHONDONTWRITEBYTECODE=1
# /data must be writable by uid 1000 (chown it on the host).
USER 1000:1000
CMD ["python", "-u", "bot.py"]
