FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
WORKDIR /opt/remote-worker

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git openssh-client python3 python3-venv python3-pip \
    xvfb x11-utils xdotool libgl1-mesa-dri libglu1-mesa clang cmake ninja-build pkg-config libgtk-3-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /opt/remote-worker/requirements.txt
RUN python3 -m venv /opt/remote-worker/.venv \
    && /opt/remote-worker/.venv/bin/pip install --no-cache-dir -r /opt/remote-worker/requirements.txt

COPY . /opt/remote-worker
ENV PATH="/opt/remote-worker/.venv/bin:${PATH}"

ENTRYPOINT ["python3", "-m", "worker.connector"]
