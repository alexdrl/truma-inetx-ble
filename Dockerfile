FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY truma_inetx/ truma_inetx/

# Pairing identity and config.json live here: mount a volume on it.
ENV TRUMA_DATA_DIR=/data
VOLUME /data

CMD ["python3", "-u", "-m", "truma_inetx.main"]
