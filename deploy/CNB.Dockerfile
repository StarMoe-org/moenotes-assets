# syntax=docker/dockerfile:1
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble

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
