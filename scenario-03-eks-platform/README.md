# Scenario 03 — Enterprise Kubernetes Platform on EKS

**Complexity:** ⭐⭐⭐⭐⭐ | **Estimated Monthly Cost:** $5,000–$10,000 | **Time to Deploy:** 6–8 hours

## Business Problem

A fintech company runs 80+ microservices across 15 development teams. Each team was managing their own EC2 instances causing configuration drift, security gaps, and inconsistent deployment practices. The goal: a shared Kubernetes platform with self-service namespaces, GitOps deployments, service mesh for mTLS, and automatic node scaling.

---

## Architecture Diagram

```
┌──────────────────────────────────────────────────────────────────┐
│                    Developer Workflow                             │
│  git push → GitHub PR → ArgoCD detects → deploys to cluster     │
└──────────────────────────┬───────────────────────────────────────┘
                           │ GitOps (ArgoCD watches Git)
┌──────────────────────────▼───────────────────────────────────────┐
│                    EKS Control Plane (AWS Managed)               │
│              k8s 1.30 | private endpoint | OIDC enabled          │
└────┬────────────────────────────────────────────────────────────┘
     │
     │  Node Groups (Karpenter-managed)
     ├─────────────────────────────────────────────────────────────
     │
┌────▼────────────────────────────────────────────────────────────┐
│                      Worker Nodes (Bottlerocket OS)              │
│                                                                  │
│  ┌─────────────────────┐   ┌────────────────────────────────┐   │
│  │   System Namespace  │   │    Team Namespaces             │   │
│  │                     │   │                                │   │
│  │  • ArgoCD           │   │  team-payments/                │   │
│  │  • cert-manager     │   │  team-orders/                  │   │
│  │  • external-secrets │   │  team-catalog/                 │   │
│  │  • aws-load-balancer│   │  team-frontend/                │   │
│  │    -controller      │   │  (ResourceQuota enforced)      │   │
│  │  • metrics-server   │   └────────────────────────────────┘   │
│  │  • karpenter        │                                         │
│  └─────────────────────┘   ┌────────────────────────────────┐   │
│                            │    Istio Service Mesh           │   │
│  ┌─────────────────────┐   │  • mTLS between all pods       │   │
│  │  Observability Stack│   │  • traffic management          │   │
│  │                     │   │  • circuit breaking            │   │
│  │  • Prometheus       │   │  • distributed tracing         │   │
│  │  • Grafana          │   └────────────────────────────────┘   │
│  │  • Loki (logs)      │                                         │
│  │  • Jaeger (traces)  │                                         │
│  └─────────────────────┘                                         │
└──────────────────────────────────────────────────────────────────┘
     │                    │                    │
┌────▼────────┐  ┌────────▼────────┐  ┌───────▼──────────────────┐
│  ECR        │  │  Secrets Mgr    │  │  CloudWatch + X-Ray      │
│  (images)   │  │  (via ESO)      │  │  (metrics + traces)      │
└─────────────┘  └─────────────────┘  └──────────────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — EKS Cluster

#### Step 1: Create EKS cluster with eksctl

```bash
# Install eksctl
curl --silent --location \
  "https://github.com/eksctl-io/eksctl/releases/latest/download/eksctl_$(uname -s)_amd64.tar.gz" \
  | tar xz -C /usr/local/bin

# Create cluster (uses k8s/cluster-config.yaml)
eksctl create cluster -f k8s/cluster-config.yaml

# Verify
kubectl get nodes -o wide
kubectl get pods -A | grep -v Running
# All system pods should be Running
```

**cluster-config.yaml highlights:**
```yaml
apiVersion: eksctl.io/v1alpha5
kind: ClusterConfig
metadata:
  name: enterprise-platform
  region: us-east-1
  version: "1.30"
privateCluster:
  enabled: true
  skipEndpointCreation: false
iam:
  withOIDC: true
  serviceAccounts:
    - metadata:
        name: aws-load-balancer-controller
        namespace: kube-system
      wellKnownPolicies:
        awsLoadBalancerController: true
    - metadata:
        name: karpenter
        namespace: karpenter
      attachPolicyARNs:
        - arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy
managedNodeGroups:
  - name: system
    instanceType: m5.xlarge
    minSize: 3
    maxSize: 3
    labels: {role: system}
    taints:
      - key: CriticalAddonsOnly
        value: "true"
        effect: NoSchedule
```

#### Step 2: Install Karpenter for autoscaling

```bash
# Install Karpenter via Helm
KARPENTER_VERSION="v0.37.0"
helm upgrade --install karpenter \
  oci://public.ecr.aws/karpenter/karpenter \
  --version "${KARPENTER_VERSION}" \
  --namespace karpenter --create-namespace \
  --set settings.clusterName=$CLUSTER_NAME \
  --set settings.interruptionQueue=$SQS_QUEUE_NAME \
  --set controller.resources.requests.cpu=1 \
  --set controller.resources.requests.memory=1Gi \
  --wait

# Apply NodePool — allows Karpenter to provision any instance type
kubectl apply -f k8s/karpenter-nodepool.yaml
kubectl apply -f k8s/karpenter-ec2nodeclass.yaml

# Verify Karpenter is working
kubectl get nodepools
kubectl get ec2nodeclasses
```

---

### Phase 2 — GitOps with ArgoCD

#### Step 3: Install ArgoCD

```bash
kubectl create namespace argocd

helm repo add argo https://argoproj.github.io/argo-helm
helm repo update

helm upgrade --install argocd argo/argo-cd \
  --namespace argocd \
  --values k8s/argocd/values.yaml \
  --wait

# Get initial admin password
ARGOCD_PASSWORD=$(kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath="{.data.password}" | base64 -d)
echo "ArgoCD password: $ARGOCD_PASSWORD"

# Port forward to access UI (or use ALB ingress)
kubectl port-forward svc/argocd-server -n argocd 8080:443 &
echo "ArgoCD UI: https://localhost:8080"

# Login via CLI
argocd login localhost:8080 \
  --username admin \
  --password $ARGOCD_PASSWORD \
  --insecure
```

#### Step 4: Register Git repository and create Application

```bash
# Add private Git repo
argocd repo add https://github.com/Chebis26/k8s-manifests \
  --username deploy-bot \
  --password $GITHUB_TOKEN

# Create ArgoCD App of Apps (manages all team apps)
kubectl apply -f - <<EOF
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: platform-apps
  namespace: argocd
spec:
  project: default
  source:
    repoURL: https://github.com/Chebis26/k8s-manifests
    targetRevision: main
    path: apps/
  destination:
    server: https://kubernetes.default.svc
    namespace: argocd
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
EOF

# Watch sync status
argocd app list
argocd app wait platform-apps --health --timeout 300
```

---

### Phase 3 — Istio Service Mesh

#### Step 5: Install Istio

```bash
# Download istioctl
curl -L https://istio.io/downloadIstio | sh -
export PATH=$PWD/istio-*/bin:$PATH

# Install Istio with production profile
istioctl install -f k8s/istio/istio-operator.yaml --verify

# Enable sidecar injection for team namespaces
for NS in team-payments team-orders team-catalog team-frontend; do
  kubectl label namespace $NS istio-injection=enabled
done

# Verify mesh
istioctl verify-install
kubectl get pods -n istio-system

# Check mTLS is enforced (PeerAuthentication)
kubectl apply -f - <<EOF
apiVersion: security.istio.io/v1beta1
kind: PeerAuthentication
metadata:
  name: default
  namespace: istio-system
spec:
  mtls:
    mode: STRICT
EOF
echo "mTLS STRICT mode enabled across all namespaces"
```

#### Step 6: Configure traffic management

```bash
# Apply VirtualService for canary deployment (10% traffic to v2)
kubectl apply -f - <<EOF
apiVersion: networking.istio.io/v1beta1
kind: VirtualService
metadata:
  name: payments-service
  namespace: team-payments
spec:
  hosts:
    - payments-service
  http:
    - route:
        - destination:
            host: payments-service
            subset: v1
          weight: 90
        - destination:
            host: payments-service
            subset: v2
          weight: 10
---
apiVersion: networking.istio.io/v1beta1
kind: DestinationRule
metadata:
  name: payments-service
  namespace: team-payments
spec:
  host: payments-service
  trafficPolicy:
    connectionPool:
      tcp:
        maxConnections: 100
      http:
        http1MaxPendingRequests: 100
    outlierDetection:
      consecutiveGatewayErrors: 5
      interval: 30s
      baseEjectionTime: 30s
  subsets:
    - name: v1
      labels:
        version: v1
    - name: v2
      labels:
        version: v2
EOF
```

---

### Phase 4 — Observability Stack

#### Step 7: Deploy Prometheus + Grafana

```bash
helm repo add prometheus-community \
  https://prometheus-community.github.io/helm-charts
helm repo update

helm upgrade --install kube-prometheus-stack \
  prometheus-community/kube-prometheus-stack \
  --namespace monitoring \
  --create-namespace \
  --values k8s/monitoring/prometheus-values.yaml \
  --wait

# Verify all pods running
kubectl get pods -n monitoring

# Get Grafana password
kubectl get secret -n monitoring kube-prometheus-stack-grafana \
  -o jsonpath="{.data.admin-password}" | base64 -d
echo ""
echo "Grafana: http://$(kubectl get svc -n monitoring kube-prometheus-stack-grafana -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')"
```

#### Step 8: Deploy Loki for log aggregation

```bash
helm repo add grafana https://grafana.github.io/helm-charts

helm upgrade --install loki grafana/loki-stack \
  --namespace monitoring \
  --set grafana.enabled=false \
  --set prometheus.enabled=false \
  --set loki.storage.type=s3 \
  --set loki.storage.s3.bucketnames=ecommerce-logs-$ACCOUNT_ID \
  --set loki.storage.s3.region=us-east-1 \
  --wait

echo "Loki collecting logs from all pods → S3 backend"
echo "Query logs in Grafana Explore: {namespace='team-payments'}"
```

---

### Phase 5 — Security Hardening

#### Step 9: Apply Pod Security Standards

```bash
# Enforce restricted PSS on all team namespaces
for NS in team-payments team-orders team-catalog team-frontend; do
  kubectl label namespace $NS \
    pod-security.kubernetes.io/enforce=restricted \
    pod-security.kubernetes.io/enforce-version=latest \
    pod-security.kubernetes.io/warn=restricted \
    pod-security.kubernetes.io/audit=restricted
done

# Apply Network Policies (deny all by default, allow explicitly)
kubectl apply -f k8s/network-policies/

# Verify a pod can NOT reach another namespace without explicit policy
kubectl run test --image=busybox -n team-payments \
  -- wget -qO- http://payments-service.team-orders/ 2>&1 || \
  echo "PASS: Cross-namespace traffic blocked by NetworkPolicy"
```

#### Step 10: External Secrets Operator (Secrets Manager → k8s secrets)

```bash
helm repo add external-secrets https://charts.external-secrets.io
helm upgrade --install external-secrets external-secrets/external-secrets \
  --namespace external-secrets --create-namespace \
  --wait

# Create ClusterSecretStore pointing to AWS Secrets Manager
kubectl apply -f - <<EOF
apiVersion: external-secrets.io/v1beta1
kind: ClusterSecretStore
metadata:
  name: aws-secrets-manager
spec:
  provider:
    aws:
      service: SecretsManager
      region: us-east-1
      auth:
        jwt:
          serviceAccountRef:
            name: external-secrets
            namespace: external-secrets
EOF

# Teams create ExternalSecret resources to pull secrets
kubectl apply -f k8s/external-secrets/

echo "Secrets syncing from AWS Secrets Manager to k8s secrets"
kubectl get externalsecrets -A
```

---

## Validation Checklist

- [ ] All system pods Running: `kubectl get pods -A`
- [ ] Karpenter provisioning nodes: `kubectl get nodes --watch`
- [ ] ArgoCD syncing from Git: `argocd app list`
- [ ] Istio sidecar in all team pods: `istioctl ps`
- [ ] mTLS enforced: `istioctl authn tls-check`
- [ ] Prometheus scraping metrics: check Grafana targets
- [ ] Loki receiving logs: query `{namespace="kube-system"}`
- [ ] NetworkPolicy blocking cross-namespace traffic
- [ ] ExternalSecrets syncing: `kubectl get es -A`
- [ ] HPA scaling: `kubectl get hpa -A`

## Key Lessons Learned

1. **Karpenter disruption budgets** — Set `PodDisruptionBudget` on all stateful workloads before enabling Karpenter spot interruption handling
2. **Istio resource overhead** — Each Envoy sidecar uses ~50MB RAM; account for this in ResourceQuota planning (factor 1.2x)
3. **ArgoCD sync waves** — Use `argocd.argoproj.io/sync-wave` annotations to control deployment order (CRDs before controllers, etc.)
4. **Bottlerocket OS** — Immutable OS; no SSH access needed (use SSM); dramatically reduces attack surface vs Amazon Linux 2
