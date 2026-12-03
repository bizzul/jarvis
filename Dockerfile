FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir uv
COPY pyproject.toml ./
COPY jarvis ./jarvis
RUN uv pip install --system --no-cache .
# Il modello di embedding entra nell'immagine: nessun download all'avvio
ENV JARVIS_EMBED_CACHE_DIR=/opt/models JARVIS_DATA_DIR=/data
RUN python -c "from jarvis.memory import Memory; Memory('/tmp/w', 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', '/opt/models').warmup()"
VOLUME /data
EXPOSE 8765
CMD ["uvicorn", "jarvis.server:app", "--host", "0.0.0.0", "--port", "8765"]
