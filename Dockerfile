FROM node:22-bookworm-slim AS ocr
WORKDIR /opt/ocr
RUN npm install --no-audit --no-fund --include=optional --save-exact @arcships/light-ocr@0.5.5

FROM ubuntu:24.04@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8
ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp/deposit-home ICBC_LIBREOFFICE=/usr/bin/soffice OMP_NUM_THREADS=2
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-venv libreoffice-writer fonts-noto-cjk ca-certificates libgomp1 libstdc++6 \
    && apt-get clean
COPY --from=ocr /usr/local/bin/node /usr/local/bin/node
COPY --from=ocr /opt/ocr/node_modules /opt/ocr/node_modules
RUN node -e "const p='/opt/ocr/node_modules/@arcships/';require(p+'light-ocr');require(p+'light-ocr-linux-'+process.arch+'-gnu/pdfium/index.cjs')"
COPY requirements.txt /opt/deposit/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /opt/deposit/requirements.txt
COPY app /opt/deposit/app
WORKDIR /opt/deposit/app
USER 1000:1000
EXPOSE 18767
CMD ["/opt/venv/bin/python", "-m", "icbc_review.deposit_server", "--host", "0.0.0.0", "--port", "18767", "--data-dir", "/data", "--auth-file", "/run/secrets/admin.json", "--node", "/usr/local/bin/node", "--ocr-module", "/opt/ocr/node_modules/@arcships/light-ocr", "--workbench", "--workspace", "deposit", "--public-url", "http://127.0.0.1:18767/deposit"]
