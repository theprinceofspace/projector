FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY entrypoint.sh /entrypoint.sh
ENV DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 7979
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=2s \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:7979/healthz', timeout=4)"
ENTRYPOINT ["sh", "/entrypoint.sh"]
