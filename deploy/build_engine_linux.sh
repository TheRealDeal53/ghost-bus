#!/usr/bin/env bash
# Build libghostdb.so for Vercel's Python runtime (Amazon Linux 2023, x86_64, glibc 2.34).
# libstdc++/libgcc are linked statically so the library has no runtime dependencies there, and
# their symbols are hidden (--exclude-libs): otherwise they bind to another C++ runtime already
# loaded in the Python process and iostream number parsing silently fails (0 segments loaded).
#   deploy/build_engine_linux.sh        -> deploy/vercel/engine/libghostdb.so
set -euo pipefail
cd "$(dirname "$0")/.."
docker run --rm --platform linux/amd64 -v "$PWD/engine:/src/engine:ro" -v "$PWD/deploy/vercel/engine:/out" \
  amazonlinux:2023 bash -c '
    dnf install -y -q gcc-c++ libstdc++-static clang cmake make >/dev/null &&
    cmake -S /src/engine -B /tmp/b -DCMAKE_BUILD_TYPE=Release -DGHOSTDB_NATIVE=OFF \
      -DCMAKE_SHARED_LINKER_FLAGS="-static-libstdc++ -static-libgcc -Wl,--exclude-libs,ALL" >/dev/null &&
    cmake --build /tmp/b --target ghostdb ghostdb_tests -j4 >/dev/null &&
    /tmp/b/ghostdb_tests > /tmp/t.log; tail -1 /tmp/t.log; grep -q "^OK" /tmp/t.log &&
    cp /tmp/b/libghostdb.so /out/ && strip /out/libghostdb.so && ldd /out/libghostdb.so'
