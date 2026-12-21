FROM python:3.12-slim
WORKDIR /service
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m tomato && mkdir /data && chown tomato /data
COPY api.py store.py support.py ./
USER tomato
ENV DB_PATH=/data/tomato.db PORT=8000
CMD ["sh","-c","exec python -m uvicorn api:app --host 0.0.0.0 --port \"$PORT\" --workers 1"]
