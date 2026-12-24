# The official image ships the browsers but not the Python packages.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.66.1 pytest==9.0.2 pytest-xdist==3.8.0 requests==2.32.5
