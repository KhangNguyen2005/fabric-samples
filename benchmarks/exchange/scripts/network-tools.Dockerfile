FROM modern-cryptography-dev:go1.26.10
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends iproute2 iperf3 python3 \
    && rm -rf /var/lib/apt/lists/*
