# Browser sandbox: loads pages for discovery and browser-mode fetches. Has network access; the address guard in
# browser.py blocks private/local destinations. Adapted from v2/Dockerfile (see v2/ANTIBOT_PROGRESS.md).
FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy

# rebrowser-playwright avoids the CDP Runtime.enable fingerprint and pins its own Chromium; playwright-stealth needs
# plain playwright alongside it; zendriver reuses the Chromium installed here (browser.py finds it by glob).
RUN pip3 install --no-cache-dir playwright playwright-stealth rebrowser-playwright zendriver pillow \
    && playwright install chromium \
    && python3 -m rebrowser_playwright install chromium

# Real Chrome (channel "chrome") when the platform supports it; Chromium remains the fallback.
ARG INSTALL_CHROME=1
RUN if [ "$INSTALL_CHROME" = "1" ]; then python3 -m rebrowser_playwright install chrome || echo "chrome not available, using chromium"; fi

WORKDIR /app
COPY browser.py /app/browser.py
ENTRYPOINT ["python3", "/app/browser.py"]
