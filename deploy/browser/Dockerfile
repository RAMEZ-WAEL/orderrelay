# The official image ships the browsers but not the Python package.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.66.1
