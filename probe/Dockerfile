FROM node:22-bookworm-slim
ARG CODEX_VERSION=0.177.3
RUN npm install --global --no-audit --no-fund @openai/codex@${CODEX_VERSION} \
 && codex --version && mkdir /vault && chown node:node /vault
# The slim base lacks a system trust store. Share Node's bundled public roots with Codex.
RUN mkdir -p /etc/ssl/certs \
 && node -p 'require("node:tls").rootCertificates.join("\n")' > /etc/ssl/certs/ca-certificates.crt \
 && test -s /etc/ssl/certs/ca-certificates.crt
COPY entry.sh /entry.sh
USER node
WORKDIR /tmp
ENTRYPOINT ["/bin/sh", "/entry.sh"]
