FROM grafana/alloy:v1.21.1@sha256:4039c971193053a84e53dd9ed3e7d4561c069256b024631cd3498a353ed7ece8
COPY --chmod=0755 alloy /bin/alloy
LABEL platform.observability.wal-fix="missing-marker-replay-oldest-v1" platform.observability.upstream="bd570c68ab36fd1328a7d50e79a4e70932a84c54" platform.observability.binary-sha256="de6a77ed065a44b063eb8446ffda6db4ab0906bd3b91372c359b37daf1851761"
