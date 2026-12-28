FROM python:3.11-slim
ARG ACRONOUS_AGENTIC_FULL=0
WORKDIR /app
# Dependencies FIRST so a code change only invalidates the COPY layer.
# (The reverse order reinstalled torch — ~2GB — on every single brain edit.)
# httpx is required for true token streaming: the openai SDK vendors its own
# http client as `httpx2` in this image, so `import httpx` fails without it.
# numpy backs the RAG vector index.
RUN pip install --no-cache-dir fastapi uvicorn pydantic requests beautifulsoup4 lxml pillow numpy httpx openai
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
# Optional self-hosted agentic libs — opt-in via --build-arg ACRONOUS_AGENTIC_FULL=1
# so the default image still builds offline-ish on the 24GB/4-core CPU box.
COPY requirements-agentic.txt /app/requirements-agentic.txt
RUN if [ "$ACRONOUS_AGENTIC_FULL" = "1" ]; then pip install --no-cache-dir -r requirements-agentic.txt; fi
COPY . /app/acronous_llm/
ENV PYTHONPATH=/app
EXPOSE 9000
CMD ["uvicorn", "acronous_llm.server:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
