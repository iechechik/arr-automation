FROM python:3.11-alpine

WORKDIR /app

COPY glue.py /app/glue.py

ENV CFGLUE_CONFIG=/app/config.json \
    SOLVERR_URL=http://solverr:8191/v1 \
    PORT=8888

EXPOSE 8888

CMD ["python", "-u", "glue.py"]
