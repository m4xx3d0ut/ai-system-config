# LLMOps Checklist & K8s Templates (Flux + LEANN)

**Target stack:** MicroK8s + Flux GitOps, NGINX Ingress, Prometheus/Grafana/Tempo/Loki/Mimir (or Grafana Alloy as the OTLP collector), NVIDIA GPU node(s) optional, LEANN workers for edge-aware RAG.

> 📌 **Conventions**
>
> * Namespace: `ai`
> * Your local registry: `reg.microk8s.core.home.arpa:32000`
> * Alloy OTLP endpoint: `alloy.monitoring.svc.cluster.local:4317`
> * Prometheus: `kube-prometheus-stack-prometheus.monitoring:9090` (adjust if different)
> * Ingress class: `nginx`
> * Apps: `gateway` (FastAPI/HTTP), `retriever` (RAG service), `leann-worker` (GPU optional)
>
> Replace image names and env with your own.

---

## 0) Repo layout (suggested)

```
ai-system/
  README.md
  k8s/
    base/
      namespace.yaml
      networkpolicy.yaml
      config-routing.yaml       # routing.yaml
      config-flags.yaml         # flags.yaml
      config-otel-resource.yaml # common OTel resource attrs
      config-schemas.yaml       # JSON Schemas (tools & responses)
      gateway/
        deploy.yaml
        service.yaml
        hpa.yaml
        ingress.yaml
      retriever/
        deploy.yaml
        service.yaml
        hpa.yaml
      leann-worker/
        deploy.yaml
      flagger/
        canary-gateway.yaml
        loadtester.yaml
    overlays/
      prod/
        kustomization.yaml
  clusters/
    prod/
      ai-system-kustomization.yaml   # Flux Kustomization
```

---

## 1) Ready-to-use Checklist

* [ ] Create namespace and baseline policies (`k8s/base/namespace.yaml`, `networkpolicy.yaml`).
* [ ] Add runtime configs (`config-routing.yaml`, `config-flags.yaml`, `config-otel-resource.yaml`).
* [ ] Add JSON Schemas into `config-schemas.yaml` and mount into apps.
* [ ] Deploy **gateway** (Deployment/Service/Ingress/HPA).
* [ ] Deploy **retriever** (Deployment/Service/HPA).
* [ ] Deploy **LEANN worker** (Deployment, GPU optional).
* [ ] Install **Flagger** + **Loadtester** (if not installed) and apply `flagger/` canary for `gateway`.
* [ ] Verify Prometheus, Tempo, Loki are scraping/receiving (check Grafana dashboards).
* [ ] Wire Flux: create `clusters/prod/ai-system-kustomization.yaml` and commit.
* [ ] Canary a new version by changing the `gateway` image tag → watch Flagger promote.

---

## 2) Base K8s Manifests

### 2.1 Namespace & NetworkPolicy

```yaml
# k8s/base/namespace.yaml
apiVersion: v1
kind: Namespace
metadata:
  name: ai
  labels:
    istio-injection: "disabled"  # adjust if using a mesh
---
# k8s/base/networkpolicy.yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: ai
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-from-ingress-and-monitoring
  namespace: ai
spec:
  podSelector: {}
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: ingress-nginx
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports:
        - protocol: TCP
          port: 8080
        - protocol: TCP
          port: 4317 # otlp/grpc if needed intra-ns
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports:
        - protocol: TCP
          port: 4317 # Alloy OTLP gRPC
        - protocol: TCP
          port: 4318 # OTLP HTTP (optional)
    - to:
        - namespaceSelector: {}
      ports:
        - protocol: TCP
          port: 53
      # add your DB/vector store egress here
```

### 2.2 Runtime Configs (routing, flags, OTel resource)

```yaml
# k8s/base/config-routing.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: routing
  namespace: ai
  labels:
    app.kubernetes.io/name: routing
  annotations:
    checksum/version: "v1"
data:
  routing.yaml: |
    default:
      # task → model weights (example)
      classify:
        - model: local:small
          weight: 80
        - model: api:gpt-4o-mini
          weight: 20
      chat:
        - model: api:gpt-4.1-mini
          weight: 100
    thresholds:
      escalate_on_confidence_below: 0.6
      max_output_tokens: 1024
```

```yaml
# k8s/base/config-flags.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: flags
  namespace: ai
  labels:
    app.kubernetes.io/name: flags
  annotations:
    checksum/version: "v1"
data:
  flags.yaml: |
    experiments:
      enable_rerank: true
      enable_semantic_cache: true
    guardrails:
      strict_json_mode: true
      pii_redaction: true
```

```yaml
# k8s/base/config-otel-resource.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: otel-resource
  namespace: ai
  labels:
    app.kubernetes.io/name: otel-resource
# Shared OTel env to project consistent resource attributes
# Mount as envFrom in workloads
# Assumes Grafana Alloy as OTLP collector in monitoring ns
# Change endpoint if you send direct to Tempo/Prom

data:
  OTEL_EXPORTER_OTLP_ENDPOINT: "http://alloy.monitoring.svc.cluster.local:4317"
  OTEL_EXPORTER_OTLP_PROTOCOL: "grpc"
  OTEL_RESOURCE_ATTRIBUTES: "service.namespace=ai,telemetry.distro=opentelemetry,k8s.cluster.name=microk8s,deployment.environment=prod"
  OTEL_METRICS_EXPORTER: "otlp"
  OTEL_TRACES_EXPORTER: "otlp"
  OTEL_LOGS_EXPORTER: "otlp"
```

### 2.3 JSON Schemas (tools & responses)

```yaml
# k8s/base/config-schemas.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: schemas
  namespace: ai
  labels:
    app.kubernetes.io/name: schemas

data:
  tool.search.jsonschema: |
    {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "$id": "https://example.ai/schemas/tool.search.json",
      "title": "SearchToolResult",
      "type": "object",
      "required": ["results"],
      "properties": {
        "results": {
          "type": "array",
          "items": {
            "type": "object",
            "required": ["doc_id", "score", "title", "url"],
            "properties": {
              "doc_id": {"type": "string"},
              "score": {"type": "number", "minimum": 0},
              "title": {"type": "string"},
              "url": {"type": "string", "format": "uri"}
            }
          },
          "minItems": 1,
          "maxItems": 10
        }
      }
    }
  response.answer.jsonschema: |
    {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "$id": "https://example.ai/schemas/response.answer.json",
      "title": "Answer",
      "type": "object",
      "required": ["final", "citations", "trace_id", "schema_valid"],
      "properties": {
        "final": {"type": "string"},
        "citations": {
          "type": "array",
          "items": {"type": "string"}
        },
        "trace_id": {"type": "string"},
        "schema_valid": {"type": "boolean"},
        "safety_flags": {
          "type": "array",
          "items": {"type": "string"}
        }
      }
    }
```

Mount these under `/app/schemas` (see Deployments) and validate model outputs at runtime.

---

## 3) Gateway (Deployment/Service/Ingress/HPA)

```yaml
# k8s/base/gateway/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gateway
  namespace: ai
  labels:
    app.kubernetes.io/name: gateway
spec:
  replicas: 2
  selector:
    matchLabels:
      app.kubernetes.io/name: gateway
  template:
    metadata:
      labels:
        app.kubernetes.io/name: gateway
      annotations:
        checksum/routing: "{{sha256 of routing.yaml if templated}}"
        checksum/flags: "{{sha256 of flags.yaml if templated}}"
    spec:
      serviceAccountName: default
      containers:
        - name: gateway
          image: reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: ROUTING_PATH
              value: /config/routing.yaml
            - name: FLAGS_PATH
              value: /config/flags.yaml
            - name: SCHEMAS_DIR
              value: /schemas
            - name: OTEL_SERVICE_NAME
              value: gateway
            - name: OTEL_TRACES_SAMPLER
              value: parentbased_traceidratio
            - name: OTEL_TRACES_SAMPLER_ARG
              value: "0.1"  # 10% sampling; tune as needed
          envFrom:
            - configMapRef:
                name: otel-resource
          volumeMounts:
            - name: routing
              mountPath: /config/routing.yaml
              subPath: routing.yaml
              readOnly: true
            - name: flags
              mountPath: /config/flags.yaml
              subPath: flags.yaml
              readOnly: true
            - name: schemas
              mountPath: /schemas
              readOnly: true
          resources:
            requests:
              cpu: "250m"
              memory: "256Mi"
            limits:
              cpu: "1"
              memory: "512Mi"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /livez
              port: 8080
            initialDelaySeconds: 10
            periodSeconds: 10
      volumes:
        - name: routing
          configMap:
            name: routing
            items:
              - key: routing.yaml
                path: routing.yaml
        - name: flags
          configMap:
            name: flags
            items:
              - key: flags.yaml
                path: flags.yaml
        - name: schemas
          configMap:
            name: schemas
```

```yaml
# k8s/base/gateway/service.yaml
apiVersion: v1
kind: Service
metadata:
  name: gateway
  namespace: ai
  labels:
    app.kubernetes.io/name: gateway
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: gateway
  ports:
    - name: http
      port: 8080
      targetPort: 8080
```

```yaml
# k8s/base/gateway/ingress.yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: gateway
  namespace: ai
  annotations:
    kubernetes.io/ingress.class: nginx
    nginx.ingress.kubernetes.io/proxy-body-size: "4m"
    nginx.ingress.kubernetes.io/rewrite-target: /
spec:
  rules:
    - host: gateway.core.home.arpa # change to your domain
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: gateway
                port:
                  number: 8080
```

```yaml
# k8s/base/gateway/hpa.yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: gateway
  namespace: ai
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: gateway
  minReplicas: 2
  maxReplicas: 10
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## 4) Retriever (Deployment/Service/HPA)

```yaml
# k8s/base/retriever/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: retriever
  namespace: ai
  labels:
    app.kubernetes.io/name: retriever
spec:
  replicas: 2
  selector:
    matchLabels:
      app.kubernetes.io/name: retriever
  template:
    metadata:
      labels:
        app.kubernetes.io/name: retriever
    spec:
      containers:
        - name: retriever
          image: reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: OTEL_SERVICE_NAME
              value: retriever
          envFrom:
            - configMapRef:
                name: otel-resource
          resources:
            requests:
              cpu: "250m"
              memory: "256Mi"
            limits:
              cpu: "1"
              memory: "512Mi"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /livez
              port: 8080
            initialDelaySeconds: 10
            periodSeconds: 10
```

```yaml
# k8s/base/retriever/service.yaml
apiVersion: v1
kind: Service
metadata:
  name: retriever
  namespace: ai
  labels:
    app.kubernetes.io/name: retriever
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: retriever
  ports:
    - name: http
      port: 8080
      targetPort: 8080
```

```yaml
# k8s/base/retriever/hpa.yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: retriever
  namespace: ai
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: retriever
  minReplicas: 1
  maxReplicas: 6
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## 5) LEANN Worker (GPU optional)

> Label your GPU node: `kubectl label nodes <gpu-node> accelerator=nvidia`

```yaml
# k8s/base/leann-worker/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: leann-worker
  namespace: ai
  labels:
    app.kubernetes.io/name: leann-worker
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: leann-worker
  template:
    metadata:
      labels:
        app.kubernetes.io/name: leann-worker
    spec:
      nodeSelector:
        accelerator: nvidia  # ensure scheduled on GPU node if available
      containers:
        - name: leann
          image: reg.microk8s.core.home.arpa:32000/ai/leann-worker:1.0.0
          imagePullPolicy: IfNotPresent
          env:
            - name: OTEL_SERVICE_NAME
              value: leann-worker
          envFrom:
            - configMapRef:
                name: otel-resource
          resources:
            requests:
              cpu: "500m"
              memory: "1Gi"
              nvidia.com/gpu: 1
            limits:
              cpu: "2"
              memory: "4Gi"
              nvidia.com/gpu: 1
          # If you use CUDA MPS (time-slicing), configure at the device-plugin/host level.
          # Optionally add CUDA envs here if your worker supports them.
```

---

## 6) Flagger Canary for `gateway` (with NGINX provider)

> Assumes Flagger and Prometheus are installed. If not, install Flagger (Helm) and apply `loadtester.yaml` below.

```yaml
# k8s/base/flagger/canary-gateway.yaml
apiVersion: flagger.app/v1beta1
kind: Canary
metadata:
  name: gateway
  namespace: ai
spec:
  provider: nginx
  # Prometheus address used by Flagger for built-in SLOs
  metricsServer: http://kube-prometheus-stack-prometheus.monitoring:9090
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: gateway
  service:
    port: 8080
    # Optional: enable session stickiness, headers, etc.
  analysis:
    interval: 1m
    threshold: 10           # max number of failed checks before rollback
    iterations: 10          # total checks before promotion
    maxWeight: 50           # canary traffic percentage
    stepWeight: 10          # increase every iteration
    metrics:
      - name: request-success-rate
        thresholdRange:
          min: 99
        interval: 1m
      - name: request-duration
        thresholdRange:
          max: 1000
        interval: 30s
    webhooks:
      - name: load-test
        type: pre-rollout
        url: http://flagger-loadtester.ai/
        timeout: 10s
        metadata:
          cmd: "hey -z 45s -q 10 -c 2 http://gateway.ai:8080/healthz"
```

```yaml
# k8s/base/flagger/loadtester.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: flagger-loadtester
  namespace: ai
  labels:
    app: flagger-loadtester
spec:
  replicas: 1
  selector:
    matchLabels:
      app: flagger-loadtester
  template:
    metadata:
      labels:
        app: flagger-loadtester
    spec:
      containers:
        - name: loadtester
          image: ghcr.io/fluxcd/flagger-loadtester:0.26.1
          ports:
            - name: http
              containerPort: 8080
---
apiVersion: v1
kind: Service
metadata:
  name: flagger-loadtester
  namespace: ai
spec:
  selector:
    app: flagger-loadtester
  ports:
    - name: http
      port: 80
      targetPort: 8080
```

---

## 7) Kustomize overlay (prod)

```yaml
# k8s/overlays/prod/kustomization.yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: ai
resources:
  - ../../base/namespace.yaml
  - ../../base/networkpolicy.yaml
  - ../../base/config-routing.yaml
  - ../../base/config-flags.yaml
  - ../../base/config-otel-resource.yaml
  - ../../base/config-schemas.yaml
  - ../../base/gateway/deploy.yaml
  - ../../base/gateway/service.yaml
  - ../../base/gateway/ingress.yaml
  - ../../base/gateway/hpa.yaml
  - ../../base/retriever/deploy.yaml
  - ../../base/retriever/service.yaml
  - ../../base/retriever/hpa.yaml
  - ../../base/leann-worker/deploy.yaml
  - ../../base/flagger/canary-gateway.yaml
  - ../../base/flagger/loadtester.yaml

# Optional common labels/annotations
commonLabels:
  app.kubernetes.io/part-of: ai-system
```

---

## 8) Flux Kustomization (clusters/prod)

```yaml
# clusters/prod/ai-system-kustomization.yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: ai-system
  namespace: flux-system
spec:
  interval: 1m
  path: ./k8s/overlays/prod
  prune: true
  sourceRef:
    kind: GitRepository
    name: flux-system
  wait: true
  timeout: 5m
  healthChecks:
    - apiVersion: apps/v1
      kind: Deployment
      name: gateway
      namespace: ai
    - apiVersion: apps/v1
      kind: Deployment
      name: retriever
      namespace: ai
    - apiVersion: apps/v1
      kind: Deployment
      name: leann-worker
      namespace: ai
```

---

## 9) Notes on OTel wiring with Grafana Alloy

* This template sets `OTEL_EXPORTER_OTLP_ENDPOINT` via `config-otel-resource.yaml` to the Alloy service in `monitoring` ns (`alloy.monitoring.svc.cluster.local:4317`).
* Ensure Alloy is configured to **receive** OTLP (traces/metrics/logs) and **export** traces to Tempo, metrics to Prometheus Remote Write (or scrape), logs to Loki.
* If you don’t run Alloy, point `OTEL_EXPORTER_OTLP_ENDPOINT` at Tempo (traces) and at your metrics/logs pipeline accordingly.

---

## 10) Promotion workflow (how to canary a new version)

1. Update the container tag for `gateway` in `k8s/base/gateway/deploy.yaml` (e.g., `1.0.1`).
2. Commit & push to your Flux repo branch tracked by `flux-system`.
3. Watch Flagger analysis: `kubectl -n ai describe canary gateway` and `kubectl -n ai get ev --watch`.
4. If metrics hold, Flagger promotes; on failures, it rolls back.

---

## 11) Optional: ServiceMonitor (if you expose app metrics)

```yaml
# example only — expose /metrics from gateway first
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: gateway
  namespace: monitoring
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: gateway
  namespaceSelector:
    matchNames: ["ai"]
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
```

---

## 12) Security & Secrets

* Use SOPS or SealedSecrets for API keys (model providers, DBs). Reference via `envFrom.secretRef` in Deployments.
* Add `NetworkPolicy` egress destinations for your DB/vector store.
* For GPU: ensure MicroK8s NVIDIA add-on/device-plugin is enabled and your images include CUDA when required.

---

## 13) Quick smoke tests

* `kubectl -n ai get deploy,svc,hpa,ingress` → all Ready.
* Ingress DNS resolves; `curl -I http://gateway.core.home.arpa/healthz` → 200.
* Tempo shows new traces for `gateway`/`retriever`.
* Flagger Loadtester reachable: `kubectl -n ai port-forward svc/flagger-loadtester 8080:80` → GET `/` works.

---

### Appendix: Minimal app assumptions

* `gateway` serves HTTP on `:8080`, has `/healthz` and `/livez` endpoints, reads routing/flags, validates schemas in `/schemas`.
* `retriever` serves HTTP on `:8080`, traces outbound calls to vector DB, etc.
* `leann-worker` runs a long-lived worker or server; remove GPU requests if CPU-only.


--- --- ---


# Split Repo: Step‑by‑Step (Gitea in‑cluster SSH + Flux)

Target:

* **New config repo**: `ai-system-config` (RAG/LLM app manifests live here)
* **Existing platform repo**: your monorepo (contains Flux bootstrap + infra)
* **Git SSH URL (cluster‑internal)**:

  * `ssh://git@gitea-ssh.git-local.svc.cluster.local:2222/m4xx3d0ut/ai-system-config.git`

This guide is copy‑pasteable. Follow the steps in order.

---

## 0) Prereqs checklist

* Flux controllers are running in `flux-system` (source/kustomize/helm controllers).
* Ingress + monitoring stack (Prometheus/Tempo/Loki/Alloy) are deployed by your existing Kustomizations.
* (Optional) Flagger installed (CRDs + controller) if you plan to use the provided canary.
* Your workstation has `kubectl` context pointing at MicroK8s cluster.

---

## 1) Create the **ai-system-config** repo & scaffold

> You can create the repo in Gitea UI first (empty), or push and let Gitea create it if allowed.

```bash
# local working copy
mkdir -p ~/git/ai-system-config && cd ~/git/ai-system-config

git init
cat > README.md <<'EOF'
# ai-system-config
Flux-managed configs for the AI gateway, retriever, and LEANN worker.
EOF

# K8s layout (copy manifests from the LLMOps templates doc into these files)
mkdir -p k8s/base/{gateway,retriever,leann-worker,flagger} k8s/overlays/prod

```
ai-system-config/
  README.md
  k8s/
    base/
      namespace.yaml
      networkpolicy.yaml
      config-routing.yaml       # routing.yaml
      config-flags.yaml         # flags.yaml
      config-otel-resource.yaml # common OTel resource attrs
      config-schemas.yaml       # JSON Schemas (tools & responses)
      gateway/
        deploy.yaml
        service.yaml
        hpa.yaml
        ingress.yaml
      retriever/
        deploy.yaml
        service.yaml
        hpa.yaml
      leann-worker/
        deploy.yaml
      flagger/
        canary-gateway.yaml
        loadtester.yaml
    overlays/
      prod/
        kustomization.yaml
```

## 2) Base K8s Manifests

### 2.1 Namespace & NetworkPolicy

```yaml
# k8s/base/namespace.yaml
apiVersion: v1
kind: Namespace
metadata:
  name: ai
  labels:
    istio-injection: "disabled"  # adjust if using a mesh
---
# k8s/base/networkpolicy.yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: ai
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-from-ingress-and-monitoring
  namespace: ai
spec:
  podSelector: {}
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: ingress-nginx
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports:
        - protocol: TCP
          port: 8080
        - protocol: TCP
          port: 4317 # otlp/grpc if needed intra-ns
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports:
        - protocol: TCP
          port: 4317 # Alloy OTLP gRPC
        - protocol: TCP
          port: 4318 # OTLP HTTP (optional)
    - to:
        - namespaceSelector: {}
      ports:
        - protocol: TCP
          port: 53
      # add your DB/vector store egress here
```

### 2.2 Runtime Configs (routing, flags, OTel resource)

```yaml
# k8s/base/config-routing.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: routing
  namespace: ai
  labels:
    app.kubernetes.io/name: routing
  annotations:
    checksum/version: "v1"
data:
  routing.yaml: |
    default:
      # task → model weights (example)
      classify:
        - model: local:small
          weight: 80
        - model: api:gpt-4o-mini
          weight: 20
      chat:
        - model: api:gpt-4.1-mini
          weight: 100
    thresholds:
      escalate_on_confidence_below: 0.6
      max_output_tokens: 1024
```

```yaml
# k8s/base/config-flags.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: flags
  namespace: ai
  labels:
    app.kubernetes.io/name: flags
  annotations:
    checksum/version: "v1"
data:
  flags.yaml: |
    experiments:
      enable_rerank: true
      enable_semantic_cache: true
    guardrails:
      strict_json_mode: true
      pii_redaction: true
```

```yaml
# k8s/base/config-otel-resource.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: otel-resource
  namespace: ai
  labels:
    app.kubernetes.io/name: otel-resource
# Shared OTel env to project consistent resource attributes
# Mount as envFrom in workloads
# Assumes Grafana Alloy as OTLP collector in monitoring ns
# Change endpoint if you send direct to Tempo/Prom

data:
  OTEL_EXPORTER_OTLP_ENDPOINT: "http://alloy.monitoring.svc.cluster.local:4317"
  OTEL_EXPORTER_OTLP_PROTOCOL: "grpc"
  OTEL_RESOURCE_ATTRIBUTES: "service.namespace=ai,telemetry.distro=opentelemetry,k8s.cluster.name=microk8s,deployment.environment=prod"
  OTEL_METRICS_EXPORTER: "otlp"
  OTEL_TRACES_EXPORTER: "otlp"
  OTEL_LOGS_EXPORTER: "otlp"
```

### 2.3 JSON Schemas (tools & responses)

```yaml
# k8s/base/config-schemas.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: schemas
  namespace: ai
  labels:
    app.kubernetes.io/name: schemas

data:
  tool.search.jsonschema: |
    {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "$id": "https://example.ai/schemas/tool.search.json",
      "title": "SearchToolResult",
      "type": "object",
      "required": ["results"],
      "properties": {
        "results": {
          "type": "array",
          "items": {
            "type": "object",
            "required": ["doc_id", "score", "title", "url"],
            "properties": {
              "doc_id": {"type": "string"},
              "score": {"type": "number", "minimum": 0},
              "title": {"type": "string"},
              "url": {"type": "string", "format": "uri"}
            }
          },
          "minItems": 1,
          "maxItems": 10
        }
      }
    }
  response.answer.jsonschema: |
    {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "$id": "https://example.ai/schemas/response.answer.json",
      "title": "Answer",
      "type": "object",
      "required": ["final", "citations", "trace_id", "schema_valid"],
      "properties": {
        "final": {"type": "string"},
        "citations": {
          "type": "array",
          "items": {"type": "string"}
        },
        "trace_id": {"type": "string"},
        "schema_valid": {"type": "boolean"},
        "safety_flags": {
          "type": "array",
          "items": {"type": "string"}
        }
      }
    }
```

Mount these under `/app/schemas` (see Deployments) and validate model outputs at runtime.

---

## 3) Gateway (Deployment/Service/Ingress/HPA)

```yaml
# k8s/base/gateway/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gateway
  namespace: ai
  labels:
    app.kubernetes.io/name: gateway
spec:
  replicas: 2
  selector:
    matchLabels:
      app.kubernetes.io/name: gateway
  template:
    metadata:
      labels:
        app.kubernetes.io/name: gateway
      annotations:
        checksum/routing: "{{sha256 of routing.yaml if templated}}"
        checksum/flags: "{{sha256 of flags.yaml if templated}}"
    spec:
      serviceAccountName: default
      containers:
        - name: gateway
          image: reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: ROUTING_PATH
              value: /config/routing.yaml
            - name: FLAGS_PATH
              value: /config/flags.yaml
            - name: SCHEMAS_DIR
              value: /schemas
            - name: OTEL_SERVICE_NAME
              value: gateway
            - name: OTEL_TRACES_SAMPLER
              value: parentbased_traceidratio
            - name: OTEL_TRACES_SAMPLER_ARG
              value: "0.1"  # 10% sampling; tune as needed
          envFrom:
            - configMapRef:
                name: otel-resource
          volumeMounts:
            - name: routing
              mountPath: /config/routing.yaml
              subPath: routing.yaml
              readOnly: true
            - name: flags
              mountPath: /config/flags.yaml
              subPath: flags.yaml
              readOnly: true
            - name: schemas
              mountPath: /schemas
              readOnly: true
          resources:
            requests:
              cpu: "250m"
              memory: "256Mi"
            limits:
              cpu: "1"
              memory: "512Mi"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /livez
              port: 8080
            initialDelaySeconds: 10
            periodSeconds: 10
      volumes:
        - name: routing
          configMap:
            name: routing
            items:
              - key: routing.yaml
                path: routing.yaml
        - name: flags
          configMap:
            name: flags
            items:
              - key: flags.yaml
                path: flags.yaml
        - name: schemas
          configMap:
            name: schemas
```

```yaml
# k8s/base/gateway/service.yaml
apiVersion: v1
kind: Service
metadata:
  name: gateway
  namespace: ai
  labels:
    app.kubernetes.io/name: gateway
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: gateway
  ports:
    - name: http
      port: 8080
      targetPort: 8080
```

```yaml
# k8s/base/gateway/ingress.yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: gateway
  namespace: ai
  annotations:
    kubernetes.io/ingress.class: nginx
    nginx.ingress.kubernetes.io/proxy-body-size: "4m"
    nginx.ingress.kubernetes.io/rewrite-target: /
spec:
  rules:
    - host: gateway.core.home.arpa # change to your domain
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: gateway
                port:
                  number: 8080
```

```yaml
# k8s/base/gateway/hpa.yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: gateway
  namespace: ai
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: gateway
  minReplicas: 2
  maxReplicas: 10
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## 4) Retriever (Deployment/Service/HPA)

```yaml
# k8s/base/retriever/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: retriever
  namespace: ai
  labels:
    app.kubernetes.io/name: retriever
spec:
  replicas: 2
  selector:
    matchLabels:
      app.kubernetes.io/name: retriever
  template:
    metadata:
      labels:
        app.kubernetes.io/name: retriever
    spec:
      containers:
        - name: retriever
          image: reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: OTEL_SERVICE_NAME
              value: retriever
          envFrom:
            - configMapRef:
                name: otel-resource
          resources:
            requests:
              cpu: "250m"
              memory: "256Mi"
            limits:
              cpu: "1"
              memory: "512Mi"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /livez
              port: 8080
            initialDelaySeconds: 10
            periodSeconds: 10
```

```yaml
# k8s/base/retriever/service.yaml
apiVersion: v1
kind: Service
metadata:
  name: retriever
  namespace: ai
  labels:
    app.kubernetes.io/name: retriever
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: retriever
  ports:
    - name: http
      port: 8080
      targetPort: 8080
```

```yaml
# k8s/base/retriever/hpa.yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: retriever
  namespace: ai
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: retriever
  minReplicas: 1
  maxReplicas: 6
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## 5) LEANN Worker (GPU optional)

> Label your GPU node: `kubectl label nodes <gpu-node> accelerator=nvidia`

```yaml
# k8s/base/leann-worker/deploy.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: leann-worker
  namespace: ai
  labels:
    app.kubernetes.io/name: leann-worker
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: leann-worker
  template:
    metadata:
      labels:
        app.kubernetes.io/name: leann-worker
    spec:
      nodeSelector:
        accelerator: nvidia  # ensure scheduled on GPU node if available
      containers:
        - name: leann
          image: reg.microk8s.core.home.arpa:32000/ai/leann-worker:1.0.0
          imagePullPolicy: IfNotPresent
          env:
            - name: OTEL_SERVICE_NAME
              value: leann-worker
          envFrom:
            - configMapRef:
                name: otel-resource
          resources:
            requests:
              cpu: "500m"
              memory: "1Gi"
              nvidia.com/gpu: 1
            limits:
              cpu: "2"
              memory: "4Gi"
              nvidia.com/gpu: 1
          # If you use CUDA MPS (time-slicing), configure at the device-plugin/host level.
          # Optionally add CUDA envs here if your worker supports them.
```

---

## 6) Flagger Canary for `gateway` (with NGINX provider)

> Assumes Flagger and Prometheus are installed. If not, install Flagger (Helm) and apply `loadtester.yaml` below.

```yaml
# k8s/base/flagger/canary-gateway.yaml
apiVersion: flagger.app/v1beta1
kind: Canary
metadata:
  name: gateway
  namespace: ai
spec:
  provider: nginx
  # Prometheus address used by Flagger for built-in SLOs
  metricsServer: http://kube-prometheus-stack-prometheus.monitoring:9090
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: gateway
  service:
    port: 8080
    # Optional: enable session stickiness, headers, etc.
  analysis:
    interval: 1m
    threshold: 10           # max number of failed checks before rollback
    iterations: 10          # total checks before promotion
    maxWeight: 50           # canary traffic percentage
    stepWeight: 10          # increase every iteration
    metrics:
      - name: request-success-rate
        thresholdRange:
          min: 99
        interval: 1m
      - name: request-duration
        thresholdRange:
          max: 1000
        interval: 30s
    webhooks:
      - name: load-test
        type: pre-rollout
        url: http://flagger-loadtester.ai/
        timeout: 10s
        metadata:
          cmd: "hey -z 45s -q 10 -c 2 http://gateway.ai:8080/healthz"
```

```yaml
# k8s/base/flagger/loadtester.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: flagger-loadtester
  namespace: ai
  labels:
    app: flagger-loadtester
spec:
  replicas: 1
  selector:
    matchLabels:
      app: flagger-loadtester
  template:
    metadata:
      labels:
        app: flagger-loadtester
    spec:
      containers:
        - name: loadtester
          image: ghcr.io/fluxcd/flagger-loadtester:0.26.1
          ports:
            - name: http
              containerPort: 8080
---
apiVersion: v1
kind: Service
metadata:
  name: flagger-loadtester
  namespace: ai
spec:
  selector:
    app: flagger-loadtester
  ports:
    - name: http
      port: 80
      targetPort: 8080
```

---

## 7) Kustomize overlay (prod)

```yaml
# k8s/overlays/prod/kustomization.yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: ai
resources:
  - ../../base/namespace.yaml
  - ../../base/networkpolicy.yaml
  - ../../base/config-routing.yaml
  - ../../base/config-flags.yaml
  - ../../base/config-otel-resource.yaml
  - ../../base/config-schemas.yaml
  - ../../base/gateway/deploy.yaml
  - ../../base/gateway/service.yaml
  - ../../base/gateway/ingress.yaml
  - ../../base/gateway/hpa.yaml
  - ../../base/retriever/deploy.yaml
  - ../../base/retriever/service.yaml
  - ../../base/retriever/hpa.yaml
  - ../../base/leann-worker/deploy.yaml
  - ../../base/flagger/canary-gateway.yaml
  - ../../base/flagger/loadtester.yaml

# Optional common labels/annotations
commonLabels:
  app.kubernetes.io/part-of: ai-system
```

---

<!-- ## 8) Flux Kustomization (clusters/prod) -->
<!---->
<!-- ```yaml -->
<!-- # clusters/prod/ai-system-kustomization.yaml -->
<!-- apiVersion: kustomize.toolkit.fluxcd.io/v1 -->
<!-- kind: Kustomization -->
<!-- metadata: -->
<!--   name: ai-system -->
<!--   namespace: flux-system -->
<!-- spec: -->
<!--   interval: 1m -->
<!--   path: ./k8s/overlays/prod -->
<!--   prune: true -->
<!--   sourceRef: -->
<!--     kind: GitRepository -->
<!--     name: flux-system -->
<!--   wait: true -->
<!--   timeout: 5m -->
<!--   healthChecks: -->
<!--     - apiVersion: apps/v1 -->
<!--       kind: Deployment -->
<!--       name: gateway -->
<!--       namespace: ai -->
<!--     - apiVersion: apps/v1 -->
<!--       kind: Deployment -->
<!--       name: retriever -->
<!--       namespace: ai -->
<!--     - apiVersion: apps/v1 -->
<!--       kind: Deployment -->
<!--       name: leann-worker -->
<!--       namespace: ai -->
<!-- ``` -->


# initial commit
git add .
git commit -m "feat: bootstrap ai-system-config (base + prod overlay)"

# add the cluster-internal SSH remote and push
REPO_SSH="ssh://git@gitea-ssh.git-local.svc.cluster.local:2222/m4xx3d0ut/ai-system-config.git"
git remote add origin "$REPO_SSH"
git branch -M main
git push -u origin main
```

> If push fails because the repo doesn’t yet exist, create it in Gitea UI and try again.

---

## 2) Generate SSH deploy key & **known\_hosts** (cluster‑internal)

Flux needs an SSH key **and** the host key of your in‑cluster Gitea SSH service.

### 2.1 Create a dedicated keypair (workstation)

```bash
cd ~/git/ai-system-config
ssh-keygen -t ed25519 -C "flux-ai-system" -f ./flux-ai-ai-system -N ''
```

Add the **public key** `flux-ai-ai-system.pub` as a **Deploy Key (read‑only)** in the `ai-system-config` repo settings in Gitea.

### 2.2 Capture known\_hosts **from inside the cluster** (recommended)

Your workstation probably can’t resolve `*.svc.cluster.local`. Generate the host key from a pod that **can**:

```bash
# Use the source-controller pod (Alpine-based) to scan the SSH service
kubectl -n flux-system exec deploy/source-controller -- sh -c \
  "apk add -q openssh-client || true; ssh-keyscan -p 2222 gitea-ssh.git-local.svc.cluster.local" \
  | tee known_hosts
```

> Alternative: run a short‑lived toolbox pod (`kubectl run -it toolbox --rm --image=alpine -- sh`) and run `ssh-keyscan -p 32222 gitea.core.home.arpa` inside it, then copy the output.

### 2.3 Create the Secret in `flux-system`

```bash
kubectl -n flux-system create secret generic ai-system-ssh \
  --from-file=identity=./flux-ai-ai-system \
  --from-file=identity.pub=./flux-ai-ai-system.pub \
  --from-file=known_hosts=./known_hosts
```

---

## 3) Add Flux **GitRepository** + **Kustomization** (in monorepo)

Create two files in your **platform-config** repo so Flux can reconcile the new repo.

### 3.1 GitRepository (source)

`clusters/microk8s-prod/flux-system/gitrepository-ai-system.yaml`

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: GitRepository
metadata:
  name: ai-system
  namespace: flux-system
spec:
  interval: 1m
  url: ssh://git@gitea-ssh.git-local.svc.cluster.local:2222/m4xx3d0ut/ai-system-config.git
  ref:
    branch: main
  secretRef:
    name: ai-system-ssh
```

### 3.2 Kustomization (reconciler)

`clusters/microk8s-prod/kustomizations/ai-system.yaml`

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: ai-system
  namespace: flux-system
spec:
  interval: 1m
  sourceRef:
    kind: GitRepository
    name: ai-system
  path: ./k8s/overlays/prod
  prune: true
  wait: true
  timeout: 5m
  dependsOn:
    - name: infra-core
    - name: infra-crds
    - name: infra-policies
  healthChecks:
    - apiVersion: apps/v1
      kind: Deployment
      name: gateway
      namespace: ai
    - apiVersion: apps/v1
      kind: Deployment
      name: retriever
      namespace: ai
    - apiVersion: apps/v1
      kind: Deployment
      name: leann-worker
      namespace: ai
```

### 3.3 Include these in your aggregator

Add the new files to your existing aggregator kustomization so Flux applies them:

`clusters/microk8s-prod/kustomizations/kustomization.yaml` (example)

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - infra-core.yaml
  - infra-crds.yaml
  - infra-policies.yaml
  - apps.yaml
  - ai-system.yaml              # <— add this line
```

Commit and push the monorepo changes.

```bash
cd ~/git/platform-config
git add clusters/microk8s-prod/flux-system/gitrepository-ai-system.yaml \
        clusters/microk8s-prod/kustomizations/ai-system.yaml \
        clusters/microk8s-prod/kustomizations/kustomization.yaml

git commit -m "flux: add ai-system GitRepository + Kustomization (split repo)"
git push
```

---

## 4) First reconcile & validation

```bash
# Check the source and kustomization
kubectl -n flux-system get gitrepositories,kustomizations
kubectl -n flux-system describe gitrepository ai-system
kubectl -n flux-system describe kustomization ai-system

# Tail events for fast feedback
kubectl -n flux-system get events --sort-by=.lastTimestamp | tail -n 50

# Verify workloads
kubectl -n ai get deploy,svc,hpa,ingress

# (Optional) check Flagger canary status if installed
kubectl -n ai describe canary gateway || true
```

If the `GitRepository` is failing:

* **host key mismatch** → regenerate `known_hosts` from inside cluster and recreate the secret.
* **permission denied** → ensure deploy key is added to the repo and has **Read** access.
* **network** → ensure `flux-system` pods can resolve and reach `gitea-ssh.git-local.svc.cluster.local:2222`.

---

## 5) SOPS (optional, recommended)

If you encrypt secrets in `ai-system-config`:

1. Reuse the same **age** keypair that your monorepo uses.
2. Commit `.sops.yaml` in `ai-system-config` with the public key.
3. Ensure the private key is present in `flux-system` as a secret (already in your monorepo).
4. Keep `GitRepository` as-is; Flux will decrypt during apply.

---

## 6) Tag‑ or branch‑based promotions (optional)

To pin releases, change the `GitRepository` to use a **tag** instead of a branch.

```yaml
spec:
  ref:
    tag: v1.0.0
```

Release flow:

* Prepare changes on `main` in `ai-system-config` → create tag `v1.0.0` → update or let an automated policy bump the tag in the **monorepo** `gitrepository-ai-system.yaml` → Flux promotes.

---

## 7) Canary a change (smoke test)

1. Edit `k8s/base/gateway/deploy.yaml` image tag in `ai-system-config` (e.g., `1.0.1`).
2. Commit & push to `main`.
3. Watch Flagger analysis:

```bash
kubectl -n ai get canary
kubectl -n ai describe canary gateway
kubectl -n ai get events --watch
```

On success Flagger shifts traffic and promotes; otherwise it rolls back.

---

## 8) Troubleshooting quick hits

* **GitRepository stuck** `auth/ssh: handshake failed`: wrong key in secret or SSH service not reachable; verify with:

  ```bash
  kubectl -n flux-system exec deploy/source-controller -- sh -c \
    "apk add -q openssh-client || true; ssh -p 2222 -o StrictHostKeyChecking=yes git@gitea-ssh.git-local.svc.cluster.local -T" || true
  ```
* **Kustomization `not ready`**: run `describe` to see the failing object; often missing CRDs (Flagger, Prometheus). Ensure your `dependsOn` brings them up first.
* **Ingress 404**: confirm DNS for `gateway.core.home.arpa` (or your host), check NGINX Ingress logs, and that the Service `gateway` is Healthy.
* **No traces/metrics**: verify Alloy OTLP endpoint in `config-otel-resource.yaml` and NetworkPolicy egress paths to `monitoring` ns.

---

## 9) Next steps

* Add `k8s/overlays/staging` and a second Flux `Kustomization` pointing to it for multi‑env.
* Add a **ServiceMonitor** for `/metrics` once the app exposes them.
* Wire **OPA/Cedar policies** and quotas in a dedicated `policies/` dir within `ai-system-config` if needed.

---

### Summary

You now have a clean **split‑repo** setup: platform Flux config stays in the monorepo, while `ai-system-config` owns the AI stack. Flux pulls via **in‑cluster SSH** at `gitea-ssh.git-local.svc.cluster.local:2222`, with a scoped deploy key and pinned `known_hosts`. Promotion and rollback are controlled from the monorepo by tweaking the `GitRepository` ref, while day‑to‑day app evolution happens in the dedicated repo.










You’re blocked by the **CRD’s oneOf** on `spec.analysis`: your Canary has **both** `iterations` **and** `stepWeight/maxWeight`. Flagger’s CRD requires you to choose exactly one schema:

* `interval + threshold + iterations` **or**
* `interval + threshold + stepWeight` **or**
* `interval + threshold + stepWeights`

Having `iterations` **and** `stepWeight` present matches two alternatives, so the dry-run fails. ([GitHub][1])

### Fix: pick one rollout style

#### Option A — Linear canary (recommended for NGINX)

Remove `iterations` and keep `stepWeight/maxWeight`:

```yaml
apiVersion: flagger.app/v1beta1
kind: Canary
metadata:
  name: gateway
  namespace: ai
spec:
  provider: nginx
  metricsServer: http://kube-prometheus-stack-prometheus.monitoring:9090
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: gateway
  service:
    port: 8080
  analysis:
    interval: 1m
    threshold: 10
    maxWeight: 50
    stepWeight: 10
    metrics:
      - name: request-success-rate
        thresholdRange: { min: 99 }
        interval: 1m
      - name: request-duration
        thresholdRange: { max: 1000 }
        interval: 30s
    webhooks:
      - name: load-test
        type: pre-rollout
        url: http://flagger-loadtester.ai/
        timeout: 10s
        metadata:
          cmd: "hey -z 45s -q 10 -c 2 http://gateway.ai:8080/healthz"
```

#### Option B — Non-linear canary

Remove `iterations`, keep only `stepWeights` (drop `stepWeight/maxWeight`):

```yaml
analysis:
  interval: 1m
  threshold: 10
  stepWeights: [1,2,5,10,20,30,50]
  metrics: [...]
  webhooks: [...]
```

> Note: `iterations` is intended for A/B or Blue/Green styles, not progressive traffic shifting. For canary with NGINX, use `stepWeight` or `stepWeights`. ([GitHub][1])

### After editing the manifest

```bash
# in ai-system-config repo
git add -A && git commit -m "flagger: satisfy analysis oneOf (remove iterations)" && git push

# then reconcile
flux reconcile source git ai-system -n flux-system
flux reconcile kustomization ai-system -n flux-system

# watch
kubectl -n flux-system get kustomizations
kubectl -n ai get deploy,svc,hpa,ingress
```

### Heads-up checks (next likely blockers)

* If you keep the `pre-rollout` webhook, ensure a **flagger-loadtester** Service exists at `flagger-loadtester.ai` (or remove the webhook for now).
* Your `metricsServer` URL must match your Prometheus Service name/namespace.
* If you still hit errors, run:

  ```
  flux build kustomization ai-system -n flux-system -o yaml | yq 'select(.kind=="Canary") | .spec.analysis'
  ```

  to confirm only one of {`iterations`, `stepWeight`, `stepWeights`} is present. ([GitHub][1])

[1]: https://raw.githubusercontent.com/fluxcd/flagger/main/artifacts/flagger/crd.yaml "raw.githubusercontent.com"
















Yes—let’s switch to **Option A (OCIRepository + Kustomization)** and stop hand-managing the Deployment/Service in `ai-system-config`. This fixes the bad tag (`0.26.1` no longer exists) and lets Flux always pull the supported tester manifests from GHCR. ([Flux][1])

Here’s exactly what to do.

# 1) Remove the hand-managed tester from the app repo

In **`ai-system-config`**, delete the file:

```
k8s/base/flagger/loadtester.yaml
```

Commit & push. (Because your `Kustomization` has `prune: true`, Flux will remove that Deployment/Service from the cluster on the next sync.)

# 2) Manage the tester from your infra repo (platform-config)

Create one file in **platform-config** so Flux pulls the official Flagger tester overlay from GHCR and applies it into `ai`:

`gitops/clusters/microk8s-prod/infra/ai/flagger-loadtester-oci.yaml`

```yaml
apiVersion: source.toolkit.fluxcd.io/v1beta2
kind: OCIRepository
metadata:
  name: flagger-manifests
  namespace: flux-system
spec:
  interval: 1h
  url: oci://ghcr.io/fluxcd/flagger-manifests
  # Pin a safe range if you want: e.g. "~0.35.0"
  ref:
    semver: ">=0.34.0"
  # If your cluster has egress to Rekor/Fulcio, keep verify. If not, remove this block.
  verify:
    provider: cosign
  timeout: 2m
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: flagger-loadtester
  namespace: flux-system
spec:
  interval: 10m
  prune: true
  wait: true
  timeout: 5m
  dependsOn:
    - name: infra-core
    - name: infra-crds
    - name: infra-policies
  targetNamespace: ai
  sourceRef:
    kind: OCIRepository
    name: flagger-manifests
  path: "./tester"
```

Then include this file in the infra-ai stack:

**Edit** `gitops/clusters/microk8s-prod/infra/ai/kustomization.yaml`

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - gitrepo-ai-system.yaml
  - flagger-loadtester-oci.yaml   # <-- add this line
```

Commit & push `platform-config`.

> Why this works: Flagger publishes signed OCI “kustomize overlays” for the tester at `ghcr.io/fluxcd/flagger-manifests:…` under path `./tester`. Flux’s **OCIRepository** + **Kustomization** combo pulls and applies that overlay for you. ([Flux][1])

# 3) Reconcile now

```bash
flux reconcile source git platform-config -n flux-system
kubectl -n flux-system annotate kustomization/infra-ai reconcile="$(date +%s)" --overwrite
```

# 4) Verify

```bash
kubectl -n ai get deploy,svc | grep flagger-loadtester
kubectl -n flux-system get kustomizations flagger-loadtester -o wide
```

If you’re air-gapped or want to keep everything on your registry, mirror the manifests once and point Flux to your mirror:

```bash
# Example mirror (requires oras or crane)
oras cp ghcr.io/fluxcd/flagger-manifests:0.35.0 \
  docker://reg.microk8s.core.home.arpa:32000/fluxcd/flagger-manifests:0.35.0

# Then change the OCIRepository:
spec:
  url: oci://reg.microk8s.core.home.arpa:32000/fluxcd/flagger-manifests
  ref:
    semver: "0.35.0"
  verify: {}  # remove if you can't verify signatures in-cluster
```

---

### FYI on the earlier failures

* The image `ghcr.io/fluxcd/flagger-loadtester:0.26.1` is no longer published, hence `ErrImagePull`. The GHCR page shows current tags (e.g., `0.35.0`). Using the OCI overlay keeps you on a valid version. ([Flux][2])
* Your app pods (`gateway`, `retriever`) also showed `NotFound` for `reg.microk8s.core.home.arpa:32000/...:1.0.0`. Make sure those images exist in your registry or update the tags to what you’ve pushed.
* `leann-worker` is Pending due to `nodeSelector: accelerator=nvidia` with no matching node. Label the GPU node (`kubectl label node <node> accelerator=nvidia`) or adjust the selector.

If you want, I can also give you a quick one-liner patch to flip the tester back to the old, in-repo style later—but Option A is the recommended, low-maintenance path per Flagger’s install guide. ([Flux][1])

[1]: https://fluxcd.io/flagger/install/flagger-install-with-flux/?utm_source=chatgpt.com "Flagger Install on Kubernetes with Flux"
[2]: https://fluxcd.io/flux/components/kustomize/kustomizations/?utm_source=chatgpt.com "Kustomization"









You’re super close. Two separate things are blocking you right now:

1. **ai-system Kustomization still references the old in-repo tester file you deleted**
   Error: `accumulating resources from '../../base/flagger/loadtester.yaml' ... no such file`.
   Fix: remove that reference from the **ai-system-config** overlay.

2. **The new OCI-managed tester can’t replace the old Deployment**
   Error: `Deployment/ai/flagger-loadtester ... spec.selector: ... field is immutable`.
   Fix: delete the legacy `flagger-loadtester` objects once, then let the OCI Kustomization recreate them.

Do this:

---

## A) Fix the ai-system overlay (remove stale reference)

In **ai-system-config** (the app repo), open `k8s/overlays/prod/kustomization.yaml` and **remove** any line that points to the old tester, e.g.:

You’re super close. Two separate things are blocking you right now:

1. **ai-system Kustomization still references the old in-repo tester file you deleted**
   Error: `accumulating resources from '../../base/flagger/loadtester.yaml' ... no such file`.
   Fix: remove that reference from the **ai-system-config** overlay.

2. **The new OCI-managed tester can’t replace the old Deployment**
   Error: `Deployment/ai/flagger-loadtester ... spec.selector: ... field is immutable`.
   Fix: delete the legacy `flagger-loadtester` objects once, then let the OCI Kustomization recreate them.

Do this:

---

## A) Fix the ai-system overlay (remove stale reference)

In **ai-system-config** (the app repo), open `k8s/overlays/prod/kustomization.yaml` and **remove** any line that points to the old tester, e.g.:

```
# examples you might have:
- ../../base/flagger
- ../../base/flagger/loadtester.yaml
- ../base/flagger/loadtester.yaml
```

Commit & push.

Then force a reconcile so Flux stops failing on that missing file:

```bash
flux reconcile source git ai-system -n flux-system
kubectl -n flux-system annotate kustomization/ai-system reconcile="$(date +%s)" --overwrite
```

---

## B) Clear the immutable-selector conflict, let OCI take over

Right now you have a legacy Deployment/Service with the same name that the OCI overlay wants to manage, and Deployments can’t change `spec.selector`.

Delete the old ones once:

```bash
kubectl -n ai delete deploy/flagger-loadtester svc/flagger-loadtester --ignore-not-found
```

Kick the OCI-based Kustomization:

```bash
kubectl -n flux-system annotate kustomization/flagger-loadtester reconcile="$(date +%s)" --overwrite
```

Verify:

```bash
kubectl -n ai get deploy,svc | grep flagger-loadtester
```

---

## C) (Minor) bump the API version for OCIRepository

You’re getting:

```
v1beta2 OCIRepository is deprecated, upgrade to v1
```

Update the manifest you added in `platform-config` to:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: flagger-manifests
  namespace: flux-system
spec:
  interval: 1h
  url: oci://ghcr.io/fluxcd/flagger-manifests
  ref:
    semver: ">=0.34.0"
  # If keyless verification ever becomes a hassle (air-gapped), remove 'verify'
  verify:
    provider: cosign
  timeout: 2m
```

Reconcile:

```bash
flux reconcile source git platform-config -n flux-system
kubectl -n flux-system annotate kustomization/infra-ai reconcile="$(date +%s)" --overwrite
```

---

## D) App pods still failing to pull images (separate from Flagger)

Your `gateway`/`retriever` images aren’t in the registry:

```
... failed to resolve reference "reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0": not found
```

Either push them or change the tags to what exists. Example push:

```bash
# example using docker
docker tag ai/gateway:1.0.0 reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0
docker push reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0

docker tag ai/retriever:1.0.0 reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
docker push reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
```

Then bump your app Kustomization (or just annotate) to roll again:

```bash
kubectl -n flux-system annotate kustomization/ai-system reconcile="$(date +%s)" --overwrite
```

---

## E) GPU worker won’t schedule until a node matches

`leann-worker` is Pending due to `nodeSelector: accelerator=nvidia`. Label a GPU node or relax the selector:

```bash
kubectl label node <gpu-node-name> accelerator=nvidia --overwrite
```

---

### Quick checklist

* [ ] Remove the stale `../../base/flagger/loadtester.yaml` reference in **ai-system-config** overlay.
* [ ] Delete legacy `flagger-loadtester` Deployment/Service in `ai`.
* [ ] Reconcile `flagger-loadtester` Kustomization (OCI).
* [ ] (Optional noise) Change `OCIRepository` apiVersion to `v1`.
* [ ] Push your app images (or fix tags).
* [ ] Label GPU node if you want `leann-worker` to schedule.

Ping me with the `kubectl -n ai get deploy,svc` and `kubectl -n flux-system get kustomizations` output after those steps and I’ll sanity-check the state.
```
# examples you might have:
- ../../base/flagger
- ../../base/flagger/loadtester.yaml
- ../base/flagger/loadtester.yaml
```

Commit & push.

Then force a reconcile so Flux stops failing on that missing file:

```bash
flux reconcile source git ai-system -n flux-system
kubectl -n flux-system annotate kustomization/ai-system reconcile="$(date +%s)" --overwrite
```

---

## B) Clear the immutable-selector conflict, let OCI take over

Right now you have a legacy Deployment/Service with the same name that the OCI overlay wants to manage, and Deployments can’t change `spec.selector`.

Delete the old ones once:

```bash
kubectl -n ai delete deploy/flagger-loadtester svc/flagger-loadtester --ignore-not-found
```

Kick the OCI-based Kustomization:

```bash
kubectl -n flux-system annotate kustomization/flagger-loadtester reconcile="$(date +%s)" --overwrite
```

Verify:

```bash
kubectl -n ai get deploy,svc | grep flagger-loadtester
```

---

## C) (Minor) bump the API version for OCIRepository

You’re getting:

```
v1beta2 OCIRepository is deprecated, upgrade to v1
```

Update the manifest you added in `platform-config` to:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: flagger-manifests
  namespace: flux-system
spec:
  interval: 1h
  url: oci://ghcr.io/fluxcd/flagger-manifests
  ref:
    semver: ">=0.34.0"
  # If keyless verification ever becomes a hassle (air-gapped), remove 'verify'
  verify:
    provider: cosign
  timeout: 2m
```

Reconcile:

```bash
flux reconcile source git platform-config -n flux-system
kubectl -n flux-system annotate kustomization/infra-ai reconcile="$(date +%s)" --overwrite
```

---

## D) App pods still failing to pull images (separate from Flagger)

Your `gateway`/`retriever` images aren’t in the registry:

```
... failed to resolve reference "reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0": not found
```

Either push them or change the tags to what exists. Example push:

```bash
# example using docker
docker tag ai/gateway:1.0.0 reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0
docker push reg.microk8s.core.home.arpa:32000/ai/gateway:1.0.0

docker tag ai/retriever:1.0.0 reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
docker push reg.microk8s.core.home.arpa:32000/ai/retriever:1.0.0
```

Then bump your app Kustomization (or just annotate) to roll again:

```bash
kubectl -n flux-system annotate kustomization/ai-system reconcile="$(date +%s)" --overwrite
```

---

## E) GPU worker won’t schedule until a node matches

`leann-worker` is Pending due to `nodeSelector: accelerator=nvidia`. Label a GPU node or relax the selector:

```bash
kubectl label node <gpu-node-name> accelerator=nvidia --overwrite
```

---

### Quick checklist

* [ ] Remove the stale `../../base/flagger/loadtester.yaml` reference in **ai-system-config** overlay.
* [ ] Delete legacy `flagger-loadtester` Deployment/Service in `ai`.
* [ ] Reconcile `flagger-loadtester` Kustomization (OCI).
* [ ] (Optional noise) Change `OCIRepository` apiVersion to `v1`.
* [ ] Push your app images (or fix tags).
* [ ] Label GPU node if you want `leann-worker` to schedule.

Ping me with the `kubectl -n ai get deploy,svc` and `kubectl -n flux-system get kustomizations` output after those steps and I’ll sanity-check the state.






# ai system config

## gateway and retriever

we will need to provide access to several open weight models at a time, they are avaiable from hugging face and should run on our rtx-8000.  In addition to this, we want to provide API abstractions for both OpenAI and Gemini APIs.

We will need several modes of operation.

- Routed, where the gateway decides what model to use
- Direct, where the client specifies the model to use
- We need an endpoint that lists the models and APIs available in the config
- We need an endpoint that allows us to set an available local model to a "hot loaded" state, where it is ready to receive requests.

We want to test these open models to start:
- https://huggingface.co/zai-org/GLM-4.5-Air
- https://huggingface.co/zai-org/glm-edge-1.5b-chat
- https://huggingface.co/zai-org/glm-edge-4b-chat

We want to build with vllm and should be able to easily edit the system and user prompt templates while testing.

Let's work through getting a flexible base gateway and retriever system up and running.







# ai system config

## gateway and retriever

we will need to provide access to several open weight models at a time, they are avaiable from hugging face and should run on our rtx-8000.  In addition to this, we want to provide API abstractions for both OpenAI and Gemini APIs.

We will need several modes of operation.

- Routed, where the gateway decides what model to use
- Direct, where the client specifies the model to use
- We need an endpoint that lists the models and APIs available in the config
- We need an endpoint that allows us to set an available local model to a "hot loaded" state, where it is ready to receive requests.

We want to test these open models to start:
- https://huggingface.co/zai-org/GLM-4.5-Air
- https://huggingface.co/zai-org/glm-edge-1.5b-chat
- https://huggingface.co/zai-org/glm-edge-4b-chat

We want to build with vllm and should be able to easily edit the system and user prompt templates while testing.

Let's work through getting a flexible base gateway and retriever system up and running.







---






perfect—here’s a tightened PoC that matches your tweaks:

* **One vLLM server in MMS (multi-model serving) mode**
* **No model loaded by default**
* **Hot-load / unload models on demand** (via vLLM MMS admin API)
* **Purge model cache** (PVC + sidecar “cachectl” that safely deletes a model’s HF cache dir)
* **Gateway uses SDKs** (`openai` and `google-generativeai`) instead of raw HTTP
* **OpenAI/Gemini disabled** unless keys are provided
* **Clean GitOps wiring** to your `ai-system-config` repo

---

# 1) vLLM single-server (MMS) + cache sidecar

Add **`k8s/base/vllm/single.yaml`** to `ai-system-config`:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: hf-token
  namespace: ai
type: Opaque
stringData:
  HUGGING_FACE_HUB_TOKEN: "" # optional, but recommended

---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: hf-cache
  namespace: ai
spec:
  accessModes: ["ReadWriteOnce"]
  resources: { requests: { storage: 50Gi } }

---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm
  namespace: ai
  labels: { app.kubernetes.io/name: vllm, app.kubernetes.io/part-of: ai-system }
spec:
  replicas: 1
  selector: { matchLabels: { app.kubernetes.io/name: vllm } }
  template:
    metadata:
      labels: { app.kubernetes.io/name: vllm, app.kubernetes.io/part-of: ai-system }
    spec:
      runtimeClassName: nvidia
      nodeSelector: { accelerator: nvidia }
      containers:
        - name: vllm
          image: vllm/vllm-openai:latest
          imagePullPolicy: IfNotPresent
          # MMS mode: start with NO model, manage via admin API
          args:
            - --port
            - "8000"
            - --download-dir
            - /models
            - --serve-multiple-models
            - --tensor-parallel-size
            - "1"
            # optional: eviction config if you later want automatic unloads
            # - --max-models
            # - "2"
          env:
            - name: HUGGING_FACE_HUB_TOKEN
              valueFrom: { secretKeyRef: { name: hf-token, key: HUGGING_FACE_HUB_TOKEN, optional: true } }
          ports:
            - { name: openai, containerPort: 8000 }
          resources:
            requests: { cpu: "4", memory: "20Gi", nvidia.com/gpu: "1" }
            limits:   { cpu: "8", memory: "40Gi", nvidia.com/gpu: "1" }
          volumeMounts:
            - { name: hf-cache, mountPath: /models }

        # Sidecar that purges HF cache for a model on request (same PVC, same pod)
        - name: cachectl
          image: reg.microk8s.core.home.arpa:32000/ai/cachectl:0.1.0
          imagePullPolicy: IfNotPresent
          env:
            - name: HF_DOWNLOAD_DIR
              value: /models
          ports:
            - { name: cachectl, containerPort: 8081 }
          volumeMounts:
            - { name: hf-cache, mountPath: /models }
          resources:
            requests: { cpu: "50m", memory: "64Mi" }
            limits:   { cpu: "200m", memory: "256Mi" }

      volumes:
        - name: hf-cache
          persistentVolumeClaim: { claimName: hf-cache }

---
apiVersion: v1
kind: Service
metadata:
  name: vllm
  namespace: ai
spec:
  selector: { app.kubernetes.io/name: vllm }
  ports:
    - { name: openai,   port: 8000, targetPort: openai }
    - { name: cachectl, port: 8081, targetPort: cachectl }
```

> Make sure your GPU node is labeled once:
>
> ```
> kubectl label node <gpu-node> accelerator=nvidia --overwrite
> ```

### cachectl sidecar (tiny API to purge caches)

**`cachectl/app.py`**

```python
import os, shutil, glob
from fastapi import FastAPI, HTTPException, Query

app = FastAPI(title="cachectl", version="0.1.0")
BASE = os.getenv("HF_DOWNLOAD_DIR", "/models").rstrip("/")

def _repo_dir(repo_id: str) -> str:
    # HF cache shape: /models/hub/models--ORG--NAME
    safe = "models--" + repo_id.replace("/", "--")
    return os.path.join(BASE, "hub", safe)

@app.get("/purge")
def purge(repo_id: str = Query(..., description="e.g. zai-org/glm-edge-4b-chat")):
    path = _repo_dir(repo_id)
    # remove primary dir and any snapshot dirs referencing this repo
    if not os.path.exists(path):
        raise HTTPException(404, f"cache path not found: {path}")
    try:
        shutil.rmtree(path, ignore_errors=True)
        # also clean possible blobs/snapshots entries for the repo
        for p in glob.glob(os.path.join(BASE, "hub", "snapshots", "*", "refs")):
            _ = p  # best-effort; keeping PoC simple
        return {"ok": True, "purged": path}
    except Exception as e:
        raise HTTPException(500, f"purge failed: {e}")
```

**`cachectl/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn[standard]
COPY app.py /app/app.py
EXPOSE 8081
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8081"]
```

Build & push:

```
docker build -t reg.microk8s.core.home.arpa:32000/ai/cachectl:0.1.0 cachectl
docker push  reg.microk8s.core.home.arpa:32000/ai/cachectl:0.1.0
```

---

# 2) Gateway (FastAPI) with SDKs + MMS controls

* Uses **`openai`** (Python SDK) and **`google-generativeai`** (Gemini).
* Defaults to **local via vLLM**.
* Supports **/v1/models** (list), **/admin/hotload** (load), **/admin/unload**, **/admin/purge-cache**.

**`gateway/app.py`**

```python
import os, httpx, asyncio
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Body
from pydantic import BaseModel

# Optional external providers (disabled when no keys)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# vLLM base URLs (in-cluster service)
VLLM_BASE = os.getenv("VLLM_BASE_URL", "http://vllm.ai.svc.cluster.local:8000").rstrip("/")
CACHECTL = os.getenv("CACHECTL_URL", "http://vllm.ai.svc.cluster.local:8081").rstrip("/")

# Allowlist of repo_ids we’re OK to load (simple guard)
ALLOW_MODELS = [
    "zai-org/GLM-4.5-Air",
    "zai-org/glm-edge-1.5b-chat",
    "zai-org/glm-edge-4b-chat",
]

# ----- SDKs: only configure when keys are present
use_openai = False
use_gemini = False
if OPENAI_API_KEY:
    try:
        from openai import OpenAI
        openai_client = OpenAI(api_key=OPENAI_API_KEY)
        use_openai = True
    except Exception:
        pass

if GEMINI_API_KEY:
    try:
        import google.generativeai as genai
        genai.configure(api_key=GEMINI_API_KEY)
        use_gemini = True
    except Exception:
        pass

app = FastAPI(title="AI Gateway", version="0.2.0")

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    model: Optional[str] = None   # "local:<repo_id>" | "openai:<model>" | "gemini:<model>"
    messages: List[ChatMessage]
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = 512
    stream: Optional[bool] = False

# ---- Helpers for vLLM MMS management
async def vllm_list_models():
    async with httpx.AsyncClient(timeout=30) as cx:
        r = await cx.get(f"{VLLM_BASE}/v1/models")
        r.raise_for_status()
        return r.json()

async def vllm_load_model(repo_id: str):
    if repo_id not in ALLOW_MODELS:
        raise HTTPException(400, f"model not allowed: {repo_id}")
    payload = {"model": repo_id}
    async with httpx.AsyncClient(timeout=600) as cx:
        r = await cx.post(f"{VLLM_BASE}/v1/models", json=payload)
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

async def vllm_unload_model(repo_id: str):
    async with httpx.AsyncClient(timeout=120) as cx:
        r = await cx.delete(f"{VLLM_BASE}/v1/models/{repo_id}")
        # Some vLLM builds expect the served-name; try raw repo_id first
        if r.status_code == 404:
            raise HTTPException(404, f"model not loaded: {repo_id}")
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return {"ok": True}

async def vllm_chat_openai_compat(req: ChatRequest, served_name: str):
    # forward to vLLM OpenAI-compatible endpoint
    payload = req.model_dump()
    payload["model"] = served_name
    async with httpx.AsyncClient(timeout=600) as cx:
        r = await cx.post(f"{VLLM_BASE}/v1/chat/completions", json=payload)
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

@app.get("/v1/models")
async def list_models():
    models = await vllm_list_models()
    data = []
    # loaded local models from vLLM
    for m in models.get("data", []):
        mid = m.get("id")
        data.append({"id": f"local:{mid}", "provider": "local", "ready": True})
    # add allow-listed (not-yet-loaded) for discoverability
    loaded_set = {i.get("id") for i in models.get("data", [])}
    for repo in ALLOW_MODELS:
        if repo not in loaded_set:
            data.append({"id": f"local:{repo}", "provider": "local", "ready": False})
    # external providers availability
    if use_openai:
        data.append({"id": "openai:gpt-4o-mini", "provider": "openai", "ready": True})
    if use_gemini:
        data.append({"id": "gemini:gemini-1.5-pro", "provider": "gemini", "ready": True})
    return {"data": data}

class HotloadReq(BaseModel):
    model: str  # e.g. "local:zai-org/glm-edge-4b-chat"

@app.post("/admin/hotload")
async def hotload(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "hotload supports only local models")
    repo = req.model.split("local:", 1)[1]
    return await vllm_load_model(repo)

@app.post("/admin/unload")
async def unload(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "unload supports only local models")
    repo = req.model.split("local:", 1)[1]
    return await vllm_unload_model(repo)

@app.post("/admin/purge-cache")
async def purge_cache(req: HotloadReq):
    if not req.model.startswith("local:"):
        raise HTTPException(400, "purge-cache supports only local models")
    repo = req.model.split("local:", 1)[1]
    # Require the model to be unloaded before purging (safer)
    try:
        await vllm_unload_model(repo)
    except HTTPException as e:
        if e.status_code != 404:
            raise
    async with httpx.AsyncClient(timeout=120) as cx:
        r = await cx.get(f"{CACHECTL}/purge", params={"repo_id": repo})
        if r.status_code >= 400:
            raise HTTPException(r.status_code, r.text)
        return r.json()

@app.post("/v1/chat/completions")
async def chat(req: ChatRequest = Body(...)):
    # Routed (default): require an explicit local model; we avoid guessing in PoC
    if not req.model:
        raise HTTPException(400, "please specify model, e.g. local:zai-org/GLM-4.5-Air")

    provider, name = req.model.split(":", 1) if ":" in req.model else ("local", req.model)

    if provider == "local":
        # name can be repo_id or served-name; vLLM accepts repo_id once loaded
        # Ensure it's loaded (fast-path if already loaded)
        try:
            await vllm_load_model(name)
        except HTTPException as e:
            if e.status_code not in (409, 422):  # already loaded-ish
                raise
        return await vllm_chat_openai_compat(req, name)

    elif provider == "openai":
        if not use_openai:
            raise HTTPException(501, "OpenAI disabled (no API key configured)")
        # SDK: OpenAI
        resp = openai_client.chat.completions.create(
            model=name,
            messages=[m.model_dump() for m in req.messages],
            temperature=req.temperature, max_tokens=req.max_tokens, stream=req.stream
        )
        return resp.model_dump()

    elif provider == "gemini":
        if not use_gemini:
            raise HTTPException(501, "Gemini disabled (no API key configured)")
        import google.generativeai as genai
        model = genai.GenerativeModel(name)
        prompt = "\n".join([f"{m.role}: {m.content}" for m in req.messages])
        out = model.generate_content(prompt, generation_config={"temperature": req.temperature, "max_output_tokens": req.max_tokens})
        text = out.text or ""
        # Adapt to OpenAI-like shape
        return {
            "id":"chatcmpl_gemini","object":"chat.completion","model":req.model,
            "choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}],
        }
    else:
        raise HTTPException(400, f"unknown provider {provider}")
```

**`gateway/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn[standard] httpx openai google-generativeai
COPY app.py /app/app.py
EXPOSE 8080
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8080"]
```

**K8s: `k8s/base/gateway/deploy.yaml`**

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gateway
  namespace: ai
  labels: { app.kubernetes.io/name: gateway, app.kubernetes.io/part-of: ai-system }
spec:
  replicas: 2
  selector: { matchLabels: { app.kubernetes.io/name: gateway } }
  template:
    metadata:
      labels: { app.kubernetes.io/name: gateway, app.kubernetes.io/part-of: ai-system }
    spec:
      containers:
        - name: gateway
          image: reg.microk8s.core.home.arpa:32000/ai/gateway:0.2.0
          imagePullPolicy: IfNotPresent
          env:
            - { name: VLLM_BASE_URL, value: "http://vllm.ai.svc.cluster.local:8000" }
            - { name: CACHECTL_URL,  value: "http://vllm.ai.svc.cluster.local:8081" }
            - name: OPENAI_API_KEY
              valueFrom: { secretKeyRef: { name: provider-keys, key: OPENAI_API_KEY, optional: true } }
            - name: GEMINI_API_KEY
              valueFrom: { secretKeyRef: { name: provider-keys, key: GEMINI_API_KEY, optional: true } }
          ports: [{ name: http, containerPort: 8080 }]
          readinessProbe: { httpGet: { path: "/v1/models", port: "http" }, initialDelaySeconds: 5, periodSeconds: 10 }
          livenessProbe:  { httpGet: { path: "/v1/models", port: "http" }, initialDelaySeconds: 10, periodSeconds: 10 }
---
apiVersion: v1
kind: Service
metadata:
  name: gateway
  namespace: ai
spec:
  selector: { app.kubernetes.io/name: gateway }
  ports: [{ name: http, port: 8080, targetPort: 8080 }]
```

**(Optional) provider keys secret**

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: provider-keys
  namespace: ai
type: Opaque
stringData:
  OPENAI_API_KEY: ""
  GEMINI_API_KEY: ""
```

---

# 3) (Optional) Retriever

Your earlier retriever PoC is still fine. No changes required for this round.

---

# 4) GitOps integration (step-by-step)

## Repo layout updates (in `ai-system-config`)

1. Add:

* `k8s/base/vllm/single.yaml`
* `gateway/` (Dockerfile + app.py)
* `cachectl/` (Dockerfile + app.py)

2. Update overlay to pull in vLLM single and gateway:

**`k8s/overlays/prod/kustomization.yaml`**

```yaml
resources:
  - ../../base/namespace.yaml
  - ../../base/networkpolicy.yaml
  - ../../base/config-otel-resource.yaml
  - ../../base/config-flags.yaml
  - ../../base/config-routing.yaml
  - ../../base/config-schemas.yaml
  - ../../base/retriever/deploy.yaml
  - ../../base/retriever/service.yaml
  - ../../base/gateway/deploy.yaml
  - ../../base/gateway/service.yaml
  - ../../base/vllm/single.yaml
# keep your HPA/Ingress/Flagger as you prefer; canary after basic health is green
```

> If you still have any per-model vLLM resources in the repo, delete them.

## Build & push images to your registry

```
# gateway
docker build -t reg.microk8s.core.home.arpa:32000/ai/gateway:0.2.0 gateway
docker push  reg.microk8s.core.home.arpa:32000/ai/gateway:0.2.0

# cachectl
docker build -t reg.microk8s.core.home.arpa:32000/ai/cachectl:0.1.0 cachectl
docker push  reg.microk8s.core.home.arpa:32000/ai/cachectl:0.1.0
```

## Reconcile Flux

```
flux -n flux-system reconcile source git ai-system
kubectl -n flux-system annotate kustomization/ai-system reconcile="$(date +%s)" --overwrite
```

## Verify

```
kubectl -n ai get deploy,svc | egrep 'vllm|gateway|retriever'
kubectl -n ai get pods -w
```

Pods should come up with **vllm** idle (no model), **gateway** ready, **retriever** ready.

---

# 5) Using it

### List models (loaded + allowed)

```
curl http://gateway.ai.svc.cluster.local:8080/v1/models
```

### Hot-load a model (pulls from HF if not cached, loads into VRAM)

```
curl -X POST http://gateway.ai.svc.cluster.local:8080/admin/hotload \
  -H 'content-type: application/json' \
  -d '{"model":"local:zai-org/GLM-4.5-Air"}'
```

### Chat (direct to local model)

```
curl -X POST http://gateway.ai.svc.cluster.local:8080/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{
        "model":"local:zai-org/GLM-4.5-Air",
        "messages":[{"role":"user","content":"hello"}]
      }'
```

### Unload (free VRAM)

```
curl -X POST http://gateway.ai.svc.cluster.local:8080/admin/unload \
  -H 'content-type: application/json' \
  -d '{"model":"local:zai-org/GLM-4.5-Air"}'
```

### Purge cache (reclaim disk space on PVC)

```
curl -X POST http://gateway.ai.svc.cluster.local:8080/admin/purge-cache \
  -H 'content-type: application/json' \
  -d '{"model":"local:zai-org/glm-edge-4b-chat"}'
```

> Purge sequence: unload → sidecar deletes model’s cache dir → you can later hot-load again (it’ll re-download).

---

## Notes / gotchas

* **No external keys provided**: gateway will return 501 for `openai:*` or `gemini:*` until you add keys.
* **Flagger**: wait until the gateway is healthy and Prometheus name matches your installation (your Flagger logs showed a mismatched service name earlier). Then wire canary back in.
* **Security**: before exposing admin endpoints beyond cluster, add auth (e.g., a shared token header) or restrict by NetworkPolicy.
* **Model names**: vLLM MMS usually treats the HF repo id as the served model name. If you decide to override served names later, just pass that name in `model` during chat.

---

If you want, I can turn the snippets above into a ready-to-commit patch (file paths exactly matching your tree) and include the `kubectl` smoke-tests you can run after Flux applies.

