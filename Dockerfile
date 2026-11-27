FROM python:3.13-slim-bookworm

RUN useradd --uid 10002 --user-group --shell /usr/sbin/nologin grader
WORKDIR /app
COPY server.py .
USER 10002:10002
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('GRADER_PORT', '8090') + '/healthz', timeout=2).close()"]
CMD ["python3", "-I", "/app/server.py"]
