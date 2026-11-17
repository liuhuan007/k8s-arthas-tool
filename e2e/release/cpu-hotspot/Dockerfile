FROM eclipse-temurin:21-jdk-jammy AS build
WORKDIR /src
COPY HotCpuApplication.java .
RUN javac -d /out HotCpuApplication.java \
    && jar --create --file /out/cpu-hotspot.jar \
        --main-class com.example.phase65.HotCpuApplication \
        -C /out com

FROM eclipse-temurin:21-jre-jammy
RUN groupadd --system hotspot \
    && useradd --system --gid hotspot --home-dir /app --shell /usr/sbin/nologin hotspot
WORKDIR /app
COPY --from=build --chown=hotspot:hotspot /out/cpu-hotspot.jar /app/cpu-hotspot.jar
USER hotspot
ENTRYPOINT ["java", "-XX:ActiveProcessorCount=1", "-jar", "/app/cpu-hotspot.jar"]
