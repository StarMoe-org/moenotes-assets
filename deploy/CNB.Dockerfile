# syntax=docker/dockerfile:1
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble

ARG PLAYFETCH_VERSION=0.92

ENV DEBIAN_FRONTEND=noninteractive \
    UV_CACHE_DIR=/opt/moenotes-assets/uv-cache \
    UV_PYTHON_INSTALL_DIR=/opt/moenotes-assets/python \
    MOENOTES_UPDATER_PYTHON=/opt/moenotes-assets/venv/bin/python \
    PATH=/opt/moenotes-assets/venv/bin:${PATH}

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        ffmpeg \
        git \
        nodejs \
        npm \
        openssh-client \
        python3 \
        python3-pip \
        rsync \
        build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m pip install --break-system-packages --no-cache-dir uv \
    && mkdir -p /opt/moenotes-assets/uv-cache /opt/moenotes-assets/python \
    && uv python install 3.13 \
    && uv venv --python 3.13 /opt/moenotes-assets/venv

RUN curl -fsSL "https://github.com/Exmeaning/playfetch/releases/download/v${PLAYFETCH_VERSION}/playfetch-v${PLAYFETCH_VERSION}-linux-amd64" \
        -o /usr/local/bin/playfetch \
    && echo "7b56b3d7ad880cf37edae44de53fedaf0cd408d0f93daa2983b286fe3502f168  /usr/local/bin/playfetch" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/playfetch

RUN curl -fsSL 'https://github.com/MetaCubeX/mihomo/releases/download/v1.19.35/mihomo-linux-amd64-compatible-v1.19.35.gz' \
        -o /tmp/mihomo.gz \
    && echo '798912cbd19709af3851cfa774870c60750f6475d78dbf3379b56c68cd81ed6f  /tmp/mihomo.gz' | sha256sum -c - \
    && gzip -dc /tmp/mihomo.gz > /usr/local/bin/mihomo \
    && chmod 0755 /usr/local/bin/mihomo && rm -f /tmp/mihomo.gz

COPY updater/requirements.txt /tmp/moenotes-assets-requirements.txt
RUN uv pip install --python /opt/moenotes-assets/venv/bin/python \
        -r /tmp/moenotes-assets-requirements.txt \
        'moto[s3]==5.2.7' \
    && rm -f /tmp/moenotes-assets-requirements.txt

WORKDIR /workspace
COPY global.json MoenotesAssets.slnx ./
COPY CSharp/MoenotesAssets.csproj CSharp/packages.lock.json CSharp/
COPY CSharp.Tests/MoenotesAssets.Tests.csproj CSharp.Tests/packages.lock.json CSharp.Tests/
RUN dotnet restore MoenotesAssets.slnx --locked-mode
COPY CSharp/ CSharp/
COPY CSharp.Tests/ CSharp.Tests/
RUN dotnet build MoenotesAssets.slnx -c Release --no-restore -warnaserror
