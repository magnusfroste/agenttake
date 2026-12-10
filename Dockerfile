FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    REEL_TRANSPORT=http \
    REEL_OUTPUT_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8000

# libatomic1: Playwright 1.65's driver needs it, and the image did not have it.
# A change to pyproject.toml reinstalled Playwright and failed the take-01
# build with exit 127 (2026-11-09).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libatomic1 \
        python3 \
        python3-pip \
        python3-venv \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies and the browser first, from pyproject.toml alone, so every
# build that only changes reel-studio's code reuses these layers. They are
# the heavy part: Chromium, its system libraries and the Python packages,
# about 1 GB, and Playwright's CDN once took 17 minutes to deliver the
# browser on a redeploy that changed one function (2026-10-13). A stub
# package lets pip resolve the project; the real one replaces it below.
COPY pyproject.toml ./
RUN mkdir -p reel_studio && touch reel_studio/__init__.py \
    && python3 -m pip install --break-system-packages . \
    && python3 -m playwright install --with-deps chromium \
    && python3 -m pip uninstall -y --break-system-packages reel-studio \
    && rm -rf reel_studio build *.egg-info

# The faces the cards ask for: without them a card fell back to DejaVu
# (2026-10-30). Inter for the cards, IBM Plex Mono for source stamps. Its own
# layer, after the browser, so adding a font never reinstalls Chromium.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-inter fonts-ibm-plex \
    && rm -rf /var/lib/apt/lists/*

# The page's own sound: the browser plays into a PulseAudio null sink of the
# session's own, recorded beside the screen, for a beat that lets the page be
# heard (sound.py). Its own layer, after the browser, so it never reinstalls
# Chromium. Without it every film is silent but for its voice, as before.
RUN apt-get update \
    && apt-get install -y --no-install-recommends pulseaudio pulseaudio-utils \
    && rm -rf /var/lib/apt/lists/*

# tini as PID 1 reaps what the server cannot: every browser a probe, a
# rehearsal or a session closes leaves its Chrome and crashpad processes to
# PID 1, and the server never waited for them. They stayed as zombies, 227 of
# them after a day of scouting, until the container's 512-process limit was
# reached and ffmpeg could not start its threads: a finished shoot failed its
# render with exit 245 (2026-12-10). Its own layer, after the browser.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

# Skatteverket's open list of test personal numbers, for the check that keeps
# a real one out of a film. Not in git; its own layer, so a code change does
# not fetch it again. A build without network still works: every number is
# then stopped.
ENV REEL_TEST_NUMBERS=/app/test-data/skatteverket-test-personnummer.txt.gz
COPY reel_studio/fetch_test_numbers.py ./reel_studio/fetch_test_numbers.py
RUN python3 reel_studio/fetch_test_numbers.py

COPY README.md ./
COPY reel_studio ./reel_studio
COPY examples ./examples
# The director handbook, served by the director_guide tool.
COPY docs ./docs
RUN python3 -m pip install --break-system-packages --no-deps .

VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-m", "reel_studio.server"]
