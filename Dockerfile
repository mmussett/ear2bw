# syntax=docker/dockerfile:1
# ear2bw: convert TIBCO BusinessWorks 6 EARs into Business Studio projects.
#
# Build:  docker build -t ear2bw .
# Run:    docker run --rm -v "$PWD:/work" ear2bw MyApp.ear -o out
#
# The image contains Python 3, a JDK 17 (java for the decompiler, javac for --verify-java)
# and the Vineflower decompiler, downloaded from Maven Central and checked against a pinned SHA-256.

ARG JDK_IMAGE=eclipse-temurin:17-jdk-noble

# ---- fetch and verify the decompiler ------------------------------------------------------
FROM ${JDK_IMAGE} AS decompiler
ARG VINEFLOWER_VERSION=1.11.1
ARG VINEFLOWER_SHA256=a615d07ddbbcd489369674f40e42df639c32be95410890b38f173d5c1e2ea39c
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /vineflower.jar \
      "https://repo1.maven.org/maven2/org/vineflower/vineflower/${VINEFLOWER_VERSION}/vineflower-${VINEFLOWER_VERSION}.jar" \
 && echo "${VINEFLOWER_SHA256}  /vineflower.jar" | sha256sum -c -

# ---- runtime ------------------------------------------------------------------------------
FROM ${JDK_IMAGE}
ARG VINEFLOWER_VERSION=1.11.1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/*

# ear2bw looks for tools/vineflower*.jar next to the script.
COPY --from=decompiler /vineflower.jar /opt/ear2bw/tools/vineflower-${VINEFLOWER_VERSION}.jar
COPY ear2bw.py LICENSE NOTICE /opt/ear2bw/

# Run unprivileged. The wrapper scripts pass --user so files written to the mounted
# folder belong to the calling user. HOME points somewhere writable for any UID.
RUN useradd --create-home --uid 10001 ear2bw
ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER ear2bw
WORKDIR /work

LABEL org.opencontainers.image.title="ear2bw" \
      org.opencontainers.image.description="Convert TIBCO BusinessWorks 6 EARs into Business Studio projects" \
      org.opencontainers.image.source="https://github.com/mmussett/ear2bw" \
      org.opencontainers.image.licenses="Apache-2.0"

ENTRYPOINT ["python3", "-I", "/opt/ear2bw/ear2bw.py"]
CMD ["--help"]
