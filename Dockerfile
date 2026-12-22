FROM python:3.12-slim

ARG WHISPER_MODEL=base.en
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HOME=/opt/models WHISPER_MODEL=${WHISPER_MODEL}
WORKDIR /app
COPY server/requirements.txt server/requirements.txt
RUN pip install --no-cache-dir -r server/requirements.txt
# Bake the speech model into the image so the container never downloads at run time.
RUN python -c "import os; from faster_whisper import WhisperModel; WhisperModel(os.environ['WHISPER_MODEL'], device='cpu', compute_type='int8')" \
 && chmod -R a+rX /opt/models
COPY server server
# History lives on a volume mounted here; the folder is created owned by the run-time user.
RUN mkdir /state && chown nobody /state

ENV HF_HUB_OFFLINE=1 SUBS_DB=/data/subs.db HISTORY_DB=/state/history.db
USER nobody
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
