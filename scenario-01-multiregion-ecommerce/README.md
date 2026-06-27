# Scenario 01 — Multi-Region Active-Active E-Commerce Platform

**Complexity:** ⭐⭐⭐⭐⭐ | **Estimated Monthly Cost:** $8,000–$15,000 | **Time to Deploy:** 4–6 hours

## Business Problem

A retail company processes 500,000 orders/day with a strict SLA of 99.99% availability (< 52 minutes downtime/year). A single-region outage during peak sales (Black Friday) caused $2M in lost revenue. The solution: active-active multi-region architecture where both regions serve live traffic simultaneously and failover is automatic within 30 seconds.

---

## Architecture Diagram

```
                         ┌──────────────────────┐
                         │    Route 53 (Latency │
                         │    + Health Check)   │
                         │    TTL = 30 seconds  │
                         └──────┬───────┬───────┘
                                │       │
               ┌────────────────┘       └────────────────┐
               │  us-east-1 (Primary)                     │  us-west-2 (Secondary)
               ▼                                          ▼
  ┌────────────────────────┐              ┌────────────────────────┐
  │      CloudFront        │              │      CloudFront         │
  │  (global edge cache)   │              │  (global edge cache)    │
  └──────────┬─────────────┘              └──────────┬─────────────┘
             │                                        │
  ┌──────────▼─────────────┐              ┌──────────▼─────────────┐
  │   ALB (public)         │              │   ALB (public)          │
  └──────────┬─────────────┘              └──────────┬─────────────┘
             │                                        │
  ┌──────────▼─────────────┐              ┌──────────▼─────────────┐
  │   EKS Cluster          │              │   EKS Cluster           │
  │  ┌─────────────────┐   │              │  ┌─────────────────┐   │
  │  │  frontend (x5)  │   │              │  │  frontend (x5)  │   │
  │  │  api-gw  (x3)   │   │              │  │  api-gw  (x3)   │   │
  │  │  orders  (x4)   │   │◄────────────►│  │  orders  (x4)   │   │
  │  │  payments(x3)   │   │  (no direct  │  │  payments(x3)   │   │
  │  │  catalog (x3)   │   │   coupling)  │  │  catalog (x3)   │   │
  │  └─────────────────┘   │              │  └─────────────────┘   │
  └──────────┬─────────────┘              └──────────┬─────────────┘
             │                                        │
  ┌──────────▼─────────────┐              ┌──────────▼─────────────┐
  │  Aurora Global DB      │◄────────────►│  Aurora Global DB       │
  │  (writer, <1s lag)     │  replication │  (reader, promoted      │
  │  orders, payments      │   ~20ms      │   on failover)          │
  └────────────────────────┘              └────────────────────────┘
             │                                        │
  ┌──────────▼──────────────────────────────▼────────┐
  │            DynamoDB Global Tables                 │
  │   sessions • cart • product-catalog • inventory   │
  │         (active-active, both regions write)       │
  └───────────────────────────────────────────────────┘
             │
  ┌──────────▼──────────────────────────────┐
  │         ElastiCache (Redis)              │
  │  per-region   • session cache            │
  │               • product cache (1hr TTL)  │
  │               • rate limiting            │
  └──────────────────────────────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — Foundation (Day 1)

#### Step 1: Bootstrap both regions

```bash
export PRIMARY_REGION="us-east-1"
export DR_REGION="us-west-2"
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

# Create S3 state buckets in both regions
for REGION in $PRIMARY_REGION $DR_REGION; do
  BUCKET="terraform-state-ecommerce-${ACCOUNT_ID}-${REGION}"
  aws s3api create-bucket --bucket $BUCKET --region $REGION \
    $([[ $REGION != "us-east-1" ]] && echo "--create-bucket-configuration LocationConstraint=$REGION")
  aws s3api put-bucket-versioning --bucket $BUCKET \
    --versioning-configuration Status=Enabled
  aws s3api put-bucket-encryption --bucket $BUCKET \
    --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"}}]}'
  echo "Created state bucket: $BUCKET"
done
```

#### Step 2: Deploy networking in both regions

```bash
cd terraform/
terraform workspace new primary
terraform init -backend-config="region=us-east-1"
terraform apply -var="region=us-east-1" -var="environment=primary"

terraform workspace new secondary
terraform init -backend-config="region=us-west-2"
terraform apply -var="region=us-west-2" -var="environment=secondary"
```

**Expected output:**
```
Apply complete! Resources: 47 added, 0 changed, 0 destroyed.
Outputs:
  vpc_id              = "vpc-0a1b2c3d4e5f"
  private_subnet_ids  = ["subnet-xxx", "subnet-yyy", "subnet-zzz"]
  eks_cluster_name    = "ecommerce-primary"
```

#### Step 3: Deploy Transit Gateway Peering (cross-region)

```bash
# Get TGW IDs from both regions
PRIMARY_TGW=$(aws ec2 describe-transit-gateways \
  --region $PRIMARY_REGION \
  --filters "Name=tag:Name,Values=ecommerce-primary-tgw" \
  --query 'TransitGateways[0].TransitGatewayId' --output text)

DR_TGW=$(aws ec2 describe-transit-gateways \
  --region $DR_REGION \
  --filters "Name=tag:Name,Values=ecommerce-secondary-tgw" \
  --query 'TransitGateways[0].TransitGatewayId' --output text)

# Create peering attachment
PEERING_ID=$(aws ec2 create-transit-gateway-peering-attachment \
  --transit-gateway-id $PRIMARY_TGW \
  --peer-transit-gateway-id $DR_TGW \
  --peer-region $DR_REGION \
  --region $PRIMARY_REGION \
  --query 'TransitGatewayPeeringAttachment.TransitGatewayAttachmentId' \
  --output text)

echo "Peering attachment created: $PEERING_ID"

# Accept peering in DR region
aws ec2 accept-transit-gateway-peering-attachment \
  --transit-gateway-attachment-id $PEERING_ID \
  --region $DR_REGION
```

---

### Phase 2 — Database Layer (Day 1–2)

#### Step 4: Deploy Aurora Global Database

```bash
# Create Aurora global cluster (primary region)
aws rds create-global-cluster \
  --global-cluster-identifier ecommerce-global \
  --engine aurora-postgresql \
  --engine-version 15.4 \
  --deletion-protection \
  --region $PRIMARY_REGION

# Create primary cluster
aws rds create-db-cluster \
  --db-cluster-identifier ecommerce-primary \
  --global-cluster-identifier ecommerce-global \
  --engine aurora-postgresql \
  --engine-version 15.4 \
  --master-username admin \
  --master-user-password $(aws secretsmanager get-secret-value \
    --secret-id ecommerce/db/password --query SecretString --output text) \
  --db-subnet-group-name ecommerce-primary-subnet-group \
  --vpc-security-group-ids $DB_SG_ID \
  --region $PRIMARY_REGION \
  --enable-cloudwatch-logs-exports postgresql \
  --deletion-protection \
  --backup-retention-period 7

# Wait for cluster to be available
aws rds wait db-cluster-available \
  --db-cluster-identifier ecommerce-primary \
  --region $PRIMARY_REGION

echo "Primary Aurora cluster ready"

# Add secondary region cluster
aws rds create-db-cluster \
  --db-cluster-identifier ecommerce-secondary \
  --global-cluster-identifier ecommerce-global \
  --engine aurora-postgresql \
  --db-subnet-group-name ecommerce-secondary-subnet-group \
  --vpc-security-group-ids $DR_DB_SG_ID \
  --region $DR_REGION

echo "Global Aurora cluster with replication active (~20ms lag)"
```

#### Step 5: Deploy DynamoDB Global Tables

```bash
# Create tables in primary region, then add replica
TABLES=("sessions" "cart" "product-catalog" "inventory")

for TABLE in "${TABLES[@]}"; do
  # Create in primary
  aws dynamodb create-table \
    --table-name ecommerce-${TABLE} \
    --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S \
    --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --billing-mode PAY_PER_REQUEST \
    --stream-specification StreamEnabled=true,StreamViewType=NEW_AND_OLD_IMAGES \
    --sse-specification Enabled=true \
    --region $PRIMARY_REGION

  aws dynamodb wait table-exists --table-name ecommerce-${TABLE} --region $PRIMARY_REGION

  # Add replica in DR region (Global Tables v2)
  aws dynamodb update-table \
    --table-name ecommerce-${TABLE} \
    --replica-updates "[{\"Create\":{\"RegionName\":\"${DR_REGION}\"}}]" \
    --region $PRIMARY_REGION

  echo "Global Table created: ecommerce-${TABLE}"
done
```

---

### Phase 3 — EKS Clusters (Day 2–3)

#### Step 6: Deploy EKS with Karpenter

```bash
# Deploy EKS cluster (both regions)
eksctl create cluster -f terraform/eks-config.yaml

# Verify cluster
kubectl get nodes
# Expected: 3+ nodes across 3 AZs

# Install Karpenter for node auto-provisioning
helm repo add karpenter https://charts.karpenter.sh/
helm repo update

helm upgrade --install karpenter karpenter/karpenter \
  --namespace karpenter \
  --create-namespace \
  --set settings.aws.clusterName=$CLUSTER_NAME \
  --set settings.aws.defaultInstanceProfile=KarpenterNodeInstanceProfile \
  --set controller.resources.requests.cpu=1 \
  --set controller.resources.requests.memory=1Gi

# Apply node pool configuration
kubectl apply -f k8s/karpenter-nodepool.yaml
```

#### Step 7: Deploy microservices

```bash
# Apply all manifests
kubectl apply -f k8s/namespaces.yaml
kubectl apply -f k8s/configmaps.yaml
kubectl apply -f k8s/secrets.yaml    # uses External Secrets Operator → Secrets Manager

# Deploy services in order (dependencies first)
for SERVICE in catalog orders payments frontend api-gateway; do
  kubectl apply -f k8s/${SERVICE}/
  kubectl rollout status deployment/${SERVICE} -n ecommerce --timeout=300s
  echo "Deployed: ${SERVICE}"
done

# Verify all pods running
kubectl get pods -n ecommerce
```

**Expected output:**
```
NAME                          READY   STATUS    RESTARTS   AGE
api-gateway-7d9f8b-x2kp9     1/1     Running   0          2m
catalog-6c8b4d-mn3q1          1/1     Running   0          3m
frontend-5f9c7b-pw2lk         1/1     Running   0          1m
orders-8b4f2a-tr8mn           1/1     Running   0          3m
payments-9c3d1b-ks7pq         1/1     Running   0          3m
```

---

### Phase 4 — Traffic & DNS (Day 3)

#### Step 8: Configure CloudFront

```bash
# Deploy CloudFront distribution pointing to both ALBs
DISTRIBUTION_ID=$(aws cloudfront create-distribution \
  --distribution-config file://terraform/cloudfront-config.json \
  --query 'Distribution.Id' --output text)

# Wait for distribution to deploy
aws cloudfront wait distribution-deployed --id $DISTRIBUTION_ID
echo "CloudFront distribution live: $DISTRIBUTION_ID"

# Get domain name
CF_DOMAIN=$(aws cloudfront get-distribution \
  --id $DISTRIBUTION_ID \
  --query 'Distribution.DomainName' --output text)
echo "CloudFront domain: $CF_DOMAIN"
```

#### Step 9: Configure Route 53 latency-based routing

```bash
HOSTED_ZONE_ID="Z1234567890ABC"  # Your hosted zone

# Primary region record (latency-based)
aws route53 change-resource-record-sets \
  --hosted-zone-id $HOSTED_ZONE_ID \
  --change-batch '{
    "Changes": [
      {
        "Action": "CREATE",
        "ResourceRecordSet": {
          "Name": "api.mystore.com",
          "Type": "A",
          "SetIdentifier": "us-east-1",
          "Region": "us-east-1",
          "HealthCheckId": "'$PRIMARY_HC_ID'",
          "AliasTarget": {
            "HostedZoneId": "'$PRIMARY_ALB_ZONE'",
            "DNSName": "'$PRIMARY_ALB_DNS'",
            "EvaluateTargetHealth": true
          }
        }
      },
      {
        "Action": "CREATE",
        "ResourceRecordSet": {
          "Name": "api.mystore.com",
          "Type": "A",
          "SetIdentifier": "us-west-2",
          "Region": "us-west-2",
          "HealthCheckId": "'$DR_HC_ID'",
          "AliasTarget": {
            "HostedZoneId": "'$DR_ALB_ZONE'",
            "DNSName": "'$DR_ALB_DNS'",
            "EvaluateTargetHealth": true
          }
        }
      }
    ]
  }'
echo "Latency-based routing configured. East Coast → us-east-1, West Coast → us-west-2"
```

---

### Phase 5 — Validation (Day 3–4)

#### Step 10: Load test and failover validation

```bash
# Install k6 load testing tool
# Run baseline load test
k6 run --vus 1000 --duration 5m scripts/load-test.js

# Expected results:
# ✓ http_req_duration p(99) < 200ms
# ✓ http_req_failed rate < 0.01%
# ✓ requests/sec > 5000

# Simulate region failure (in staging!)
echo "Simulating us-east-1 failure..."
aws route53 update-health-check \
  --health-check-id $PRIMARY_HC_ID \
  --disabled

# Verify traffic shifts to us-west-2 within 30 seconds
sleep 30
curl -s https://api.mystore.com/health | jq '.region'
# Expected: "us-west-2"

# Re-enable primary
aws route53 update-health-check \
  --health-check-id $PRIMARY_HC_ID \
  --no-disabled

echo "Failover test complete. RTO: < 30 seconds"
```

#### Step 11: Verify database replication

```bash
# Check Aurora Global replication lag
aws rds describe-global-clusters \
  --global-cluster-identifier ecommerce-global \
  --query 'GlobalClusters[0].GlobalClusterMembers[*].{Role:IsWriter,ARN:DBClusterArn}'

# Check DynamoDB Global Table replication
aws dynamodb describe-table \
  --table-name ecommerce-sessions \
  --query 'Table.Replicas[*].{Region:RegionName,Status:ReplicaStatus}'
# Expected: both regions ACTIVE
```

---

## Validation Checklist

- [ ] Route 53 health checks both GREEN
- [ ] CloudFront cache hit ratio > 80%
- [ ] Aurora Global replication lag < 100ms
- [ ] DynamoDB Global Tables both ACTIVE
- [ ] EKS pods all Running in both regions
- [ ] Load test p99 < 200ms at 1000 concurrent users
- [ ] Failover completes in < 30 seconds
- [ ] WAF blocking SQL injection test payloads

## Estimated Monthly Cost

| Service | us-east-1 | us-west-2 | Total |
|---------|-----------|-----------|-------|
| EKS (nodes) | $1,200 | $1,200 | $2,400 |
| Aurora Global | $800 | $400 | $1,200 |
| DynamoDB | $300 | $300 | $600 |
| CloudFront | $400 | — | $400 |
| ElastiCache | $400 | $400 | $800 |
| ALB + NAT | $300 | $300 | $600 |
| **Total** | | | **~$6,000** |

## Key Lessons Learned

1. **DynamoDB conflict resolution** — Use last-writer-wins carefully; for cart/inventory use conditional writes with version attributes
2. **Aurora failover promotion** — Takes 60–90 seconds to promote secondary to writer; use DynamoDB Global Tables for writes that need instant cross-region availability
3. **CloudFront cache invalidation** — Budget for invalidation costs during deployments; use versioned S3 paths instead
4. **Karpenter vs Cluster Autoscaler** — Karpenter provisions nodes 3x faster and supports spot interruption handling natively
