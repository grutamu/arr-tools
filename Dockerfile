FROM python:3.15-alpine
COPY triage.py /app/triage.py
CMD ["python", "-u", "/app/triage.py"]
