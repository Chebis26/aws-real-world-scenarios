# Scenario 08 — FinOps: $500K/Year Cloud Cost Reduction

**Complexity:** ⭐⭐⭐ | **Savings:** $40,000–$50,000/month | **Time to Implement:** 4–6 weeks

## Business Problem

A mid-size company is spending $1.2M/year on AWS. The CFO has mandated a 40% reduction target. Engineering leadership believes the infrastructure is "right-sized" but has no data to back this up. This scenario walks through the systematic FinOps process that identified and captured $500K in annual savings.

---

## Cost Reduction Map

```
STARTING SPEND: $1,200,000/year
│
├── EC2 Rightsizing ──────────────────────────────► -$144,000/year
│   (overprovisioned by avg 47%)
│
├── Reserved Instances + Savings Plans ──────────► -$180,000/year
│   (was 100% on-demand)
│
├── Spot Instances for non-prod ─────────────────► -$72,000/year
│   (dev/test/staging = 60% of compute)
│
├── S3 Lifecycle + Intelligent Tiering ──────────► -$36,000/year
│   (45TB in Standard, should be IA/Glacier)
│
├── Idle/Orphaned Resources ──────────────────────► -$24,000/year
│   (unattached EBS, idle ELBs, old snapshots)
│
├── NAT Gateway optimization ─────────────────────► -$18,000/year
│   (moved traffic to VPC endpoints)
│
└── Data Transfer costs ──────────────────────────► -$26,000/year
    (inter-AZ + cross-region optimized)
                                                    ─────────────
TOTAL SAVINGS:                                      $500,000/year
TARGET MET: 41.7% reduction
```

---

## Step-by-Step Execution

### Phase 1 — Discover and Baseline

#### Step 1: Enable Cost Explorer and tagging

```bash
# Enable Cost Explorer
aws ce update-cost-allocation-tags-status \
  --cost-allocation-tags-with-status \
    TagKey=Environment,Status=Active \
    TagKey=Team,Status=Active \
    TagKey=Project,Status=Active \
    TagKey=CostCenter,Status=Active

# Find untagged resources (these are invisible to FinOps)
python3 scripts/untagged_resources.py --output untagged-report.csv

# Expected findings:
# 234 EC2 instances missing Environment tag
# 89 RDS instances missing Team tag
# 1,456 S3 buckets missing CostCenter tag
```

#### Step 2: Pull cost breakdown

```bash
# Monthly cost by service (last 3 months)
python3 scripts/cost_report.py --months 3 --group-by SERVICE

# Cost by account
python3 scripts/cost_report.py --months 3 --group-by LINKED_ACCOUNT

# Cost by tag (requires tags to be active)
aws ce get-cost-and-usage \
  --time-period Start=$(date -d '90 days ago' +%Y-%m-01),End=$(date +%Y-%m-01) \
  --granularity MONTHLY \
  --metrics UnblendedCost \
  --group-by Type=TAG,Key=Environment \
  --query 'ResultsByTime[*].Groups[*].{Env:Keys[0],Cost:Metrics.UnblendedCost.Amount}' \
  --output table
```

---

### Phase 2 — EC2 Rightsizing

#### Step 3: Get Compute Optimizer recommendations

```bash
# Enable Compute Optimizer (free)
aws compute-optimizer update-enrollment-status \
  --status Active \
  --include-member-accounts

# Wait 24-48 hours for initial analysis, then pull recommendations

# Get EC2 rightsizing recommendations
aws compute-optimizer get-ec2-instance-recommendations \
  --filters Name=finding,Values=Overprovisioned \
  --query 'instanceRecommendations[*].{
    Instance:instanceArn,
    CurrentType:currentInstanceType,
    RecommendedType:recommendationOptions[0].instanceType,
    EstimatedMonthlySavings:recommendationOptions[0].estimatedMonthlySavings.value,
    CPUUtilization:utilizationMetrics[?name==`CPU`].value|[0]
  }' \
  --output table \
  --region us-east-1 | head -50

# Export full report to CSV
python3 scripts/rightsizing_report.py --output rightsizing-opportunities.csv

# Expected: 847 recommendations, avg 47% overprovisioned
# Top opportunity: 120x m5.4xlarge → m5.xlarge (CPU avg 8%, memory 12%)
```

#### Step 4: Execute rightsizing (phased approach)

```bash
# Phase A: Resize obvious wins (CPU < 5% average over 2 weeks)
# Use instance scheduler to find idle hours
aws scheduler create-schedule \
  --name stop-dev-instances-nights \
  --schedule-expression "cron(0 20 ? * MON-FRI *)" \
  --schedule-expression-timezone "America/New_York" \
  --target '{
    "Arn": "arn:aws:scheduler:::aws-sdk:ec2:stopInstances",
    "RoleArn": "'$SCHEDULER_ROLE_ARN'",
    "Input": "{\"InstanceIds\": '$DEV_INSTANCE_IDS'}"
  }' \
  --flexible-time-window '{"Mode":"OFF"}'

# Resize specific instances via automation
python3 scripts/resize_instances.py \
  --input rightsizing-opportunities.csv \
  --filter "environment=dev,cpu_avg<10" \
  --dry-run
```

---

### Phase 3 — Reserved Instances + Savings Plans

#### Step 5: Analyze and purchase Savings Plans

```bash
# Get Savings Plans recommendation from Cost Explorer
aws ce get-savings-plans-purchase-recommendation \
  --savings-plans-type COMPUTE_SP \
  --term-in-years ONE_YEAR \
  --payment-option NO_UPFRONT \
  --lookback-period-in-days SIXTY_DAYS \
  --query '{
    EstimatedROI:SavingsPlansPurchaseRecommendationDetails[0].EstimatedROI,
    HourlyCommitment:SavingsPlansPurchaseRecommendationDetails[0].HourlyCommitmentToPurchase,
    EstimatedSavings:SavingsPlansPurchaseRecommendationDetails[0].EstimatedSavingsAmount
  }'

# Output example:
# EstimatedROI: 28.5%
# HourlyCommitment: $12.50/hour ($109,500/year)
# EstimatedSavings: $180,000/year

# Purchase Compute Savings Plan (covers EC2, Lambda, Fargate across all regions)
aws savingsplans create-savings-plan \
  --savings-plan-offering-id $(aws savingsplans describe-savings-plans-offerings \
    --savings-plan-type ComputeSP \
    --payment-option NoUpfront \
    --durations 31536000 \
    --query 'searchResults[0].offeringId' --output text) \
  --commitment 12.50 \
  --tags Name=primary-compute-sp,PurchasedBy=FinOps

echo "Savings Plan purchased. Savings kick in within 24 hours."
```

#### Step 6: Spot Instances for non-production

```bash
# Move dev/staging ECS services to Spot
cat > ecs-spot-capacity-provider.json << 'EOF'
{
  "name": "FARGATE_SPOT",
  "capacityProviderStrategy": [{
    "capacityProvider": "FARGATE_SPOT",
    "weight": 4,
    "base": 0
  }, {
    "capacityProvider": "FARGATE",
    "weight": 1,
    "base": 1
  }]
}
EOF

# Update dev cluster to use 80% Spot
for SERVICE in $(aws ecs list-services --cluster dev-cluster \
  --query serviceArns --output text); do
  aws ecs update-service \
    --cluster dev-cluster \
    --service $SERVICE \
    --capacity-provider-strategy \
      capacityProvider=FARGATE_SPOT,weight=4 \
      capacityProvider=FARGATE,weight=1,base=1
done

echo "Dev/staging now running 80% Fargate Spot. Estimated savings: $6,000/month"
```

---

### Phase 4 — S3 and Data Transfer

#### Step 7: S3 Intelligent-Tiering + Lifecycle

```bash
# Enable S3 Intelligent-Tiering on large buckets
for BUCKET in $(aws s3 ls | awk '{print $3}' | \
  xargs -I{} bash -c 'SIZE=$(aws s3 ls s3://{} --recursive --human-readable \
    --summarize | grep Total | awk "{print \$3}"); \
    [[ "${SIZE%T*}" -gt 1 ]] 2>/dev/null && echo {}'); do

  # Enable Intelligent-Tiering for objects > 30 days old
  aws s3api put-bucket-intelligent-tiering-configuration \
    --bucket $BUCKET \
    --id enable-tiering \
    --intelligent-tiering-configuration '{
      "Id": "enable-tiering",
      "Status": "Enabled",
      "Tierings": [
        {"Days": 90, "AccessTier": "ARCHIVE_ACCESS"},
        {"Days": 180, "AccessTier": "DEEP_ARCHIVE_ACCESS"}
      ]
    }'
  echo "Intelligent-Tiering enabled on $BUCKET"
done

# Add lifecycle rule for log buckets (Glacier after 90 days)
aws s3api put-bucket-lifecycle-configuration \
  --bucket application-logs-$ACCOUNT_ID \
  --lifecycle-configuration '{
    "Rules": [{
      "Status": "Enabled",
      "Filter": {"Prefix": ""},
      "Transitions": [
        {"Days": 30, "StorageClass": "STANDARD_IA"},
        {"Days": 90, "StorageClass": "GLACIER"}
      ],
      "Expiration": {"Days": 2557}
    }]
  }'
```

#### Step 8: Replace NAT Gateway with VPC Endpoints

```bash
# Find top data consumers through NAT Gateway
aws logs filter-log-events \
  --log-group-name /vpc/flow-logs \
  --filter-pattern "[version, account, eni, source, destination, srcport, destport, protocol, packets, bytes, start, end, action, status]" \
  --query 'events[*].message' \
  --output text | python3 scripts/analyze_nat_traffic.py

# Top consumers through NAT:
# S3 API calls: 2.3TB/month
# EC2 SSM agent: 450GB/month
# ECR image pulls: 890GB/month
# Total: 3.64TB × $0.045/GB = $1,980/month through NAT

# Replace with VPC endpoints (free for gateway, ~$7/month per interface endpoint)
ENDPOINTS=("s3" "dynamodb" "ecr.api" "ecr.dkr" "ssm" "ssmmessages" "ec2messages")
for SVC in "${ENDPOINTS[@]}"; do
  aws ec2 create-vpc-endpoint \
    --vpc-id $VPC_ID \
    --service-name com.amazonaws.$REGION.$SVC \
    --vpc-endpoint-type $([ "$SVC" = "s3" ] || [ "$SVC" = "dynamodb" ] \
      && echo Gateway || echo Interface) \
    --subnet-ids $PRIVATE_SUBNET_IDS \
    --region $REGION
  echo "Endpoint created: $SVC"
done

echo "Estimated savings: $1,980/month NAT traffic - $200/month endpoints = $1,780/month"
```

---

### Phase 5 — Idle Resource Cleanup

#### Step 9: Find and remove orphaned resources

```bash
# Find idle resources with Python automation
python3 scripts/find_idle_resources.py --output idle-resources.json

# Review the report
cat idle-resources.json | python3 -m json.tool | head -100

# Typical findings:
# - 23 unattached EBS volumes: $460/month
# - 8 idle Elastic IPs: $29/month
# - 4 unused Classic Load Balancers: $100/month
# - 156 old snapshots (>180 days): $312/month
# Total: ~$900/month in orphaned resources

# Safe cleanup with 14-day grace period tagging
python3 scripts/tag_for_deletion.py \
  --input idle-resources.json \
  --grace-period-days 14

# After 14 days, delete confirmed idle resources
python3 scripts/cleanup_idle_resources.py \
  --input idle-resources.json \
  --confirmed
```

#### Step 10: Monthly FinOps review automation

```bash
# Schedule monthly cost report to Slack
aws scheduler create-schedule \
  --name monthly-finops-report \
  --schedule-expression "cron(0 9 1 * ? *)" \
  --target '{
    "Arn": "'$FINOPS_LAMBDA_ARN'",
    "RoleArn": "'$SCHEDULER_ROLE_ARN'",
    "Input": "{\"report_type\": \"monthly\", \"notify_slack\": true}"
  }' \
  --flexible-time-window '{"Mode":"OFF"}'

echo "Monthly FinOps report scheduled for 1st of each month"
```

---

## Results Dashboard

```
MONTH 1: -$28,000  (idle cleanup + Savings Plans)
MONTH 2: -$39,000  (rightsizing complete)
MONTH 3: -$44,000  (Spot + S3 lifecycle)
MONTH 4: -$41,500  (sustained)
─────────────────────────────
ANNUALIZED: -$502,000/year  ✓ Target exceeded
```

## Key Lessons Learned

1. **Tagging is the foundation** — You cannot optimize what you cannot attribute. Fix tagging before anything else
2. **Savings Plans > Reserved Instances** — Compute Savings Plans cover EC2/Lambda/Fargate across all regions and instance families; more flexible
3. **Rightsize before reserving** — Don't lock in Reserved Instances at current over-provisioned sizes; rightsize first, then commit
4. **NAT Gateway is expensive at scale** — S3 and DynamoDB gateway endpoints are free; always use them
5. **FinOps is cultural, not just technical** — Engineers need cost visibility in their dashboards; tag by team and show them their bill weekly
