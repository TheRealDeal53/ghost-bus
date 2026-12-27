# The whole site in one container: the same pages and the same API code as ghost-bus-one.vercel.app.
#   docker build -f deploy/Dockerfile -t ghost-bus . && docker run -p 8000:8000 ghost-bus     ->  http://localhost:8000
# No accounts, keys or database. Phone alerts are the one thing missing: they use Vercel's scheduler.
FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ cmake make && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY engine engine
RUN cmake -S engine -B /b -DCMAKE_BUILD_TYPE=Release -DGHOSTDB_NATIVE=OFF -DCMAKE_SHARED_LINKER_FLAGS="-static-libstdc++ -static-libgcc -Wl,--exclude-libs,ALL" \
    && cmake --build /b --target ghostdb -j4 && strip /b/libghostdb.so
COPY deploy/vercel/pyproject.toml deploy/vercel/pyproject.toml
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('deploy/vercel/pyproject.toml', 'rb'))['project']['dependencies'] + ['uvicorn>=0.30']))" > requirements.txt \
    && pip install --no-cache-dir --prefix /deps -r requirements.txt && cp -r /deps/. /usr/local/
COPY . .
RUN python deploy/prepare.py && mkdir -p deploy/vercel/engine && cp /b/libghostdb.so deploy/vercel/engine/

FROM python:3.12-slim
COPY --from=build /deps /usr/local
COPY --from=build /src/deploy/vercel /site
RUN useradd --no-create-home rider
USER rider
WORKDIR /site
ENV HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
# Also what keeps an idle server's memory of "which trips have had a bus today" up to date. A 503 (the agency is down) is still alive.
HEALTHCHECK --interval=2m --timeout=20s --start-period=20s CMD ["python", "-c", "import os, urllib.request as u, urllib.error as e\ntry: u.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/api/health\", timeout=15)\nexcept e.HTTPError: pass"]
CMD ["python", "serve.py"]
