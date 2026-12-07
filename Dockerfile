FROM python:3.15-alpine
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY triage.py bot.py /app/
WORKDIR /app
CMD ["python", "-u", "bot.py"]
