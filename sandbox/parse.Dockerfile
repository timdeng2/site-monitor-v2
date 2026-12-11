# Parse sandbox: runs generated parser code with no network (see src/site_monitor/sandbox.py for the run flags).
FROM python:3.12-slim

RUN pip install --no-cache-dir parsel==1.10.0 lxml==5.3.0 \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin parser

COPY harness.py /app/harness.py

USER parser
WORKDIR /tmp
ENTRYPOINT ["python3", "-I", "/app/harness.py"]
