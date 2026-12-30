# Build context must be the repository root, so the vendored Arthas launcher can be copied in.
FROM eclipse-temurin:21-jdk-jammy AS build
WORKDIR /src
COPY e2e/release/cpu-hotspot/HotCpuApplication.java .
RUN javac -d /out HotCpuApplication.java \
    && jar --create --file /out/cpu-hotspot.jar \
        --main-class com.example.HotCpuApplication \
        -C /out com

FROM eclipse-temurin:21-jre-jammy
# The readiness probe and the harness both shell out to `ps`, which the base image lacks.
RUN apt-get update \
    && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 hotspot \
    && useradd --system --uid 10001 --gid hotspot --home-dir /tmp --shell /usr/sbin/nologin hotspot
WORKDIR /app
COPY --from=build --chown=hotspot:hotspot /out/cpu-hotspot.jar /app/cpu-hotspot.jar
# Arthas only attaches if a launcher already sits at one of its detection paths; the
# platform cannot copy one in at runtime because the root filesystem is read-only.
COPY --chown=hotspot:hotspot tools/arthas/arthas-boot.jar /app/arthas/arthas-boot.jar
USER 10001:10001
# Launching by main class instead of -jar keeps the class name in argv, which is what
# the readiness probe greps for.
ENTRYPOINT ["java", "-XX:ActiveProcessorCount=1", "-cp", "/app/cpu-hotspot.jar", "com.example.HotCpuApplication"]
