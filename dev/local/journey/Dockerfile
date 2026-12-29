FROM rust:1.100.1-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev util-linux curl && rm -rf /var/lib/apt/lists/*
RUN rustup target add wasm32-unknown-unknown
COPY install-wasm-tools.sh /tmp/
RUN bash /tmp/install-wasm-tools.sh /opt/wasm
WORKDIR /components
COPY --from=components Cargo.toml Cargo.lock ./
COPY --from=components guest ./guest
COPY --from=components wit ./wit
COPY --from=components template ./template
COPY --from=components host ./host
COPY --from=components builtin ./builtin
COPY --from=components agent ./agent
RUN cargo fetch --locked --target wasm32-unknown-unknown && cargo fetch --locked --target "$(rustc -vV | sed -n 's/^host: //p')"
COPY --from=api /usr/local/ /usr/local/
COPY --from=api /app/ /app/
COPY --from=radar /usr/local/bin/aberration-host /opt/host
RUN install -d -o 14001 -g 14001 -m 0750 /run/worker /work
ENV PATH="/opt/wasm/bin:${PATH}" COMPONENTS_DIR=/components COMPONENT_HOST=/opt/host COMPONENT_BUILD_DIR=/work HOME=/work
USER 14001:14001
CMD ["/app/bin/python","-m","off_key_domain.services.components.sandbox_worker","--listen","/run/worker/worker.sock"]
