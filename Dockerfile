# Ghost Bus on Linux.
#   docker build --target engine -t ghostbus-engine .   # build + run the C++ test suites
#   docker build --target profile -t ghostbus-profile . # + perf and bpftrace for profiling
#   docker compose up                                   # Kafka + PostGIS + rider service
FROM ubuntu:24.04 AS engine
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake ninja-build clang libgtest-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY engine engine
# portable build (no -march=native) so the image runs on any host of the same arch
RUN cmake -S engine -B engine/build -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo -DGHOSTDB_NATIVE=OFF \
      -DCMAKE_CXX_FLAGS="-fno-omit-frame-pointer" \
    && cmake --build engine/build \
    && engine/build/ghostdb_tests \
    && (cd engine/build && ctest --output-on-failure)

FROM engine AS profile
RUN apt-get update && apt-get install -y --no-install-recommends \
      linux-tools-common linux-tools-generic bpftrace python3 \
    && rm -rf /var/lib/apt/lists/*
COPY bench bench
COPY docker/profile.sh docker/profile.sh
ENTRYPOINT ["bash", "docker/profile.sh"]

FROM python:3.12-slim AS app
RUN apt-get update && apt-get install -y --no-install-recommends clang \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=engine /src/engine/build/libghostdb.so engine/build/libghostdb.so
COPY --from=engine /src/engine/build/ghostdb_shell engine/build/ghostdb_shell
COPY pyproject.toml README.md ./
COPY python python
COPY config config
COPY scripts scripts
RUN pip install --no-cache-dir -e .   # core only: no torch/TensorFlow/JAX in the serving image
EXPOSE 8000
ENTRYPOINT ["scripts/docker-entry.sh"]
CMD ["python", "-m", "ghostbus.service", "--source", "kafka", "--bootstrap", "kafka:9092", "--host", "0.0.0.0"]
