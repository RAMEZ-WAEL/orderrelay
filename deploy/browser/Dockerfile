# The official image ships the browsers but not the Python packages.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2
RUN pip install --no-cache-dir --break-system-packages playwright==1.66.1 pytest==9.0.2 pytest-xdist==3.8.0 requests==2.32.5
