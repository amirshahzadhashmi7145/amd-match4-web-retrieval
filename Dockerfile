# Reference build. The published image is assembled by .github/workflows/image.yml, which appends
# the same three layers (Python packages, model weights, app code) onto the same mandated base
# without pulling it, because the base alone is 29 GiB. Both routes give the same filesystem.
FROM rocm/pytorch:rocm10.0_ubuntu26.04_py3.14_pytorch_release_2.13.0

WORKDIR /app

# 1. Python packages, kept out of the base image's site-packages. numpy and torch come from the base.
COPY app/requirements.txt app/requirements-ocr.txt /tmp/
RUN pip install --no-cache-dir --target /opt/m4/site -r /tmp/requirements.txt \
 && pip install --no-cache-dir --target /opt/m4/site --no-deps -r /tmp/requirements-ocr.txt \
 && cd /opt/m4/site && rm -rf numpy* torch* bin PIL pillow* Pillow* sympy* mpmath* /tmp/requirements*.txt

# 2. Model weights. Evaluation has no network, so they ship in the image.
#    Fetch first:  hf download Qwen/Qwen3-4B-Instruct-2507 --local-dir models/llm
COPY models/ /models/

# 3. The agent.
COPY app/ /app/
RUN mkdir -p /app/corpus /app/output /app/index && chmod 1777 /app/corpus /app/output /app/index

ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONUNBUFFERED=1

# No port. start.sh begins loading the model (unix socket only), then sleeps so the harness can exec in.
CMD ["sh", "/app/start.sh"]
