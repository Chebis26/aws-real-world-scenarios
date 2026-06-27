# Scenario 05 — Multi-Region Disaster Recovery (RTO < 1 Hour)

**Complexity:** ⭐⭐⭐⭐ | **Estimated Monthly Cost:** $1,500–$3,000 | **Time to Deploy:** 4–5 hours

## Business Problem

A healthcare SaaS company processes patient records and has contractual obligations for 99.9% availability with a Recovery Time Objective (RTO) of 60 minutes and Recovery Point Objective (RPO) of 15 minutes. A single-region failure must trigger automatic detection and semi-automated failover.

---

## DR Strategy: Warm Standby

```
PRIMARY REGION (us-east-1) — Full capacity, serving 100% traffic
         ┌─────────────────────────────────────────┐
         │  ALB → ECS (Fargate) → RDS Aurora       │
         │  S3 (patient docs) → DynamoDB (sessions)│
         │  Secrets Manager → KMS                  │
         └──────────────┬──────────────────────────┘
                        │ Continuous replication
                        │ • RDS: < 5min lag
                        │ • S3: CRR real-time
                        │ • Secrets: manual sync
                        │ • DynamoDB Global Tables
                        ▼
DR REGION (us-west-2) — Warm standby, 20% capacity, NOT serving traffic
         ┌─────────────────────────────────────────┐
         │  ALB (stopped) → ECS (1 task/service)  │
         │  RDS Aurora Reader → S3 replica        │
         │  DynamoDB replica → Secrets Manager    │
         └─────────────────────────────────────────┘
                        │
                        │ On DR Trigger (automated):
                        ▼
DR REGION becomes PRIMARY — scale up, promote DB, shift DNS
         ┌─────────────────────────────────────────┐
         │  ALB → ECS (auto-scales to full)        │
         │  RDS Aurora (promoted to writer)        │
         │  Route 53 health check shifts traffic   │
         └─────────────────────────────────────────┘

RTO: ~45 minutes (DB promotion 5min + ECS scale 10min + DNS TTL 30min)
RPO: ~15 minutes (RDS replication lag)
```

---

## Step-by-Step Execution

### Phase 1 — Primary Region Setup

#### Step 1: Deploy primary infrastructure

```bash
cd terraform/
export PRIMARY_REGION=us-east-1
export DR_REGION=us-west-2

terraform apply \
  -var="region=${PRIMARY_REGION}" \
  -var="is_primary=true" \
  -var="ecs_desired_count=10"

# Capture outputs
PRIMARY_ALB_DNS=$(terraform output -raw alb_dns_name)
PRIMARY_DB_CLUSTER=$(terraform output -raw rds_cluster_id)
echo "Primary ALB: $PRIMARY_ALB_DNS"
echo "Primary DB: $PRIMARY_DB_CLUSTER"
```

#### Step 2: Enable RDS automated backups and Cross-Region replica

```bash
# Enable automated backups (required for cross-region replica)
aws rds modify-db-cluster \
  --db-cluster-identifier $PRIMARY_DB_CLUSTER \
  --backup-retention-period 7 \
  --preferred-backup-window "02:00-03:00" \
  --region $PRIMARY_REGION \
  --apply-immediately

# Create Cross-Region read replica cluster in DR region
aws rds create-db-cluster \
  --db-cluster-identifier healthcare-dr \
  --replication-source-identifier \
    $(aws rds describe-db-clusters \
      --db-cluster-identifier $PRIMARY_DB_CLUSTER \
      --region $PRIMARY_REGION \
      --query 'DBClusters[0].DBClusterArn' --output text) \
  --engine aurora-postgresql \
  --db-subnet-group-name healthcare-dr-subnet \
  --vpc-security-group-ids $DR_DB_SG \
  --region $DR_REGION

echo "Waiting for DR cluster to be available..."
aws rds wait db-cluster-available \
  --db-cluster-identifier healthcare-dr \
  --region $DR_REGION
echo "DR replica cluster ready"
```

#### Step 3: Configure S3 Cross-Region Replication

```bash
PRIMARY_BUCKET="healthcare-docs-primary-${ACCOUNT_ID}"
DR_BUCKET="healthcare-docs-dr-${ACCOUNT_ID}"

# Enable versioning on both buckets (required for CRR)
for BUCKET in $PRIMARY_BUCKET $DR_BUCKET; do
  REGION=$([ "$BUCKET" == "$PRIMARY_BUCKET" ] && echo $PRIMARY_REGION || echo $DR_REGION)
  aws s3api put-bucket-versioning \
    --bucket $BUCKET \
    --versioning-configuration Status=Enabled \
    --region $REGION
done

# Configure replication
aws s3api put-bucket-replication \
  --bucket $PRIMARY_BUCKET \
  --replication-configuration '{
    "Role": "'$S3_REPLICATION_ROLE_ARN'",
    "Rules": [{
      "Status": "Enabled",
      "Filter": {},
      "Destination": {
        "Bucket": "arn:aws:s3:::'$DR_BUCKET'",
        "ReplicationTime": {
          "Status": "Enabled",
          "Time": {"Minutes": 15}
        },
        "Metrics": {
          "Status": "Enabled",
          "EventThreshold": {"Minutes": 15}
        }
      },
      "DeleteMarkerReplication": {"Status": "Enabled"}
    }]
  }' \
  --region $PRIMARY_REGION

echo "S3 CRR configured with 15-minute SLA"
```

---

### Phase 2 — DR Region Warm Standby

#### Step 4: Deploy warm standby in DR region

```bash
# Deploy DR infrastructure at reduced capacity
cd terraform/
terraform workspace new dr
terraform apply \
  -var="region=${DR_REGION}" \
  -var="is_primary=false" \
  -var="ecs_desired_count=2"   # minimal warm standby

DR_ALB_DNS=$(terraform output -raw alb_dns_name)
echo "DR standby deployed: $DR_ALB_DNS (not serving traffic)"
```

#### Step 5: Configure Route 53 health checks

```bash
# Health check on primary
PRIMARY_HC=$(aws route53 create-health-check \
  --caller-reference "primary-$(date +%s)" \
  --health-check-config \
    Type=HTTPS,\
    FullyQualifiedDomainName=$PRIMARY_ALB_DNS,\
    RequestInterval=10,\
    FailureThreshold=3,\
    Port=443,\
    ResourcePath=/health \
  --query 'HealthCheck.Id' --output text)

# Primary DNS record with health check
aws route53 change-resource-record-sets \
  --hosted-zone-id $HOSTED_ZONE_ID \
  --change-batch '{
    "Changes": [
      {
        "Action": "UPSERT",
        "ResourceRecordSet": {
          "Name": "app.healthcare.com",
          "Type": "A",
          "SetIdentifier": "primary",
          "Failover": "PRIMARY",
          "HealthCheckId": "'$PRIMARY_HC'",
          "AliasTarget": {
            "HostedZoneId": "'$PRIMARY_ALB_ZONE'",
            "DNSName": "'$PRIMARY_ALB_DNS'",
            "EvaluateTargetHealth": true
          }
        }
      },
      {
        "Action": "UPSERT",
        "ResourceRecordSet": {
          "Name": "app.healthcare.com",
          "Type": "A",
          "SetIdentifier": "dr",
          "Failover": "SECONDARY",
          "AliasTarget": {
            "HostedZoneId": "'$DR_ALB_ZONE'",
            "DNSName": "'$DR_ALB_DNS'",
            "EvaluateTargetHealth": true
          }
        }
      }
    ]
  }'

echo "Route 53 failover routing configured"
echo "Primary fails → auto-routes to DR within 30 seconds"
```

---

### Phase 3 — Automated DR Lambda

#### Step 6: Deploy DR orchestration Lambda

```bash
# This Lambda handles the DR runbook automatically
# Triggered by CloudWatch alarm → SNS → Lambda

cat > lambda/dr_handler/handler.py << 'LAMBDA'
import boto3, json, os, time

rds = boto3.client("rds", region_name=os.environ["DR_REGION"])
ecs = boto3.client("ecs", region_name=os.environ["DR_REGION"])
r53 = boto3.client("route53")
sns = boto3.client("sns")

def handler(event, context):
    print("DR activation triggered:", json.dumps(event))
    results = []

    # Step 1: Promote RDS read replica to writer
    print("Step 1: Promoting RDS replica...")
    rds.promote_read_replica_db_cluster(
        DBClusterIdentifier=os.environ["DR_DB_CLUSTER"]
    )
    # Poll until promotion complete (~5 min)
    for _ in range(60):
        status = rds.describe_db_clusters(
            DBClusterIdentifier=os.environ["DR_DB_CLUSTER"]
        )["DBClusters"][0]["Status"]
        if status == "available":
            break
        time.sleep(10)
    results.append("RDS promoted to writer")

    # Step 2: Scale ECS services to full capacity
    print("Step 2: Scaling ECS services...")
    services = ecs.list_services(cluster=os.environ["DR_ECS_CLUSTER"])["serviceArns"]
    for svc in services:
        ecs.update_service(
            cluster=os.environ["DR_ECS_CLUSTER"],
            service=svc,
            desiredCount=int(os.environ.get("FULL_DESIRED_COUNT", "10"))
        )
    results.append(f"ECS scaled up: {len(services)} services")

    # Step 3: Notify team
    sns.publish(
        TopicArn=os.environ["ALERT_TOPIC"],
        Subject="DR ACTIVATED — us-west-2 now PRIMARY",
        Message=f"Disaster Recovery activated.\n\nActions taken:\n" + "\n".join(f"• {r}" for r in results) + "\n\nValidate at: https://app.healthcare.com"
    )
    return {"status": "DR_ACTIVATED", "actions": results}
LAMBDA

# Deploy Lambda
zip -j dr-handler.zip lambda/dr_handler/handler.py
aws lambda create-function \
  --function-name healthcare-dr-activator \
  --runtime python3.12 \
  --handler handler.handler \
  --role $DR_LAMBDA_ROLE_ARN \
  --zip-file fileb://dr-handler.zip \
  --timeout 600 \
  --environment "Variables={
    DR_REGION=$DR_REGION,
    DR_DB_CLUSTER=healthcare-dr,
    DR_ECS_CLUSTER=healthcare-dr-cluster,
    FULL_DESIRED_COUNT=10,
    ALERT_TOPIC=$SNS_TOPIC_ARN
  }"
```

---

### Phase 4 — DR Testing

#### Step 7: Run full DR drill (quarterly practice)

```bash
echo "=== DISASTER RECOVERY DRILL ==="
echo "Simulating primary region failure..."
DRILL_START=$(date +%s)

# Disable primary health check to simulate failure
aws route53 update-health-check \
  --health-check-id $PRIMARY_HC \
  --disabled

# Measure time to DNS cutover
echo "Waiting for DNS to shift to DR region..."
while true; do
  RESOLVED=$(dig +short app.healthcare.com | head -1)
  if [[ "$RESOLVED" == "$DR_ALB_IP" ]]; then
    CUTOVER_TIME=$(($(date +%s) - DRILL_START))
    echo "DNS cutover complete in ${CUTOVER_TIME} seconds"
    break
  fi
  sleep 5
done

# Manually trigger DR Lambda (in real DR, CloudWatch alarm does this)
aws lambda invoke \
  --function-name healthcare-dr-activator \
  --payload '{"trigger":"drill"}' \
  dr-response.json

cat dr-response.json | jq .

# Measure total RTO
TOTAL_RTO=$(($(date +%s) - DRILL_START))
echo ""
echo "=== DRILL RESULTS ==="
echo "DNS cutover: ${CUTOVER_TIME}s"
echo "Total RTO: ${TOTAL_RTO}s ($(($TOTAL_RTO / 60)) minutes)"
echo "Target RTO: 3600s (60 minutes)"

[[ $TOTAL_RTO -lt 3600 ]] && echo "PASS: RTO target met" || echo "FAIL: RTO exceeded"

# Restore primary
aws route53 update-health-check \
  --health-check-id $PRIMARY_HC \
  --no-disabled
echo "Primary health check re-enabled. Drill complete."
```

---

## DR Runbook (Condensed)

```
1. PagerDuty alert fires (primary health check failing)       [0:00]
2. Incident commander joins #incidents channel                [0:05]
3. Confirm primary region is actually down (not false alarm)  [0:10]
4. Execute DR Lambda (or manually trigger via console)        [0:15]
   - RDS replica promoted (auto, ~5 min)
   - ECS scaled to full capacity (auto, ~10 min)
5. Validate DR environment health                             [0:25]
   curl https://app.healthcare.com/health
6. DNS failover confirmed (Route 53 automatic)                [0:30]
7. Notify stakeholders, start incident comms                  [0:35]
8. Monitor for 30 minutes                                     [1:05]
────────────────────────────────────────────────────
Total RTO: ~45 minutes (target: 60 minutes) ✓
```

## Key Lessons Learned

1. **Test DR quarterly** — A DR plan never tested is not a DR plan; run drills or you'll discover gaps during an actual disaster
2. **RDS promotion time** — Aurora replica-to-writer promotion takes 5–10 minutes; factor this into your RTO
3. **DNS TTL matters** — Set TTL to 30–60 seconds in Route 53 health check records; a 5-minute TTL adds 5 minutes to your RTO
4. **Data validation after failover** — Always run data integrity checks after promoting a replica; replication lag means some writes may be missing
