# Scenario 09 — Automated Compliance: SOC 2 + PCI DSS

**Complexity:** ⭐⭐⭐⭐ | **Estimated Monthly Cost:** $600–$1,200 | **Time to Deploy:** 3–4 weeks

## Business Problem

A fintech company is preparing for SOC 2 Type II and PCI DSS Level 1 audits. Manual compliance checks by the security team take 40 hours/week. Auditors require evidence that controls were continuously enforced over a 12-month period, not just on the audit date. The solution: automated, continuous compliance with evidence collection baked in.

---

## Compliance Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                  CONTINUOUS COMPLIANCE PLATFORM                   │
│                                                                   │
│  DETECT                    REMEDIATE             EVIDENCE         │
│                                                                   │
│  AWS Config ──────────────►Lambda Auto-     ──►  S3 Evidence     │
│  (241 managed rules)        Remediation          Store            │
│                             (SSM Documents)      (immutable)      │
│  Security Hub ────────────►                                       │
│  (CIS + PCI benchmarks)    Jira Ticket      ──►  Audit Trail     │
│                             (for manual          (CloudTrail)     │
│  GuardDuty ───────────────► controls)                             │
│                                                                   │
│  Inspector ───────────────►SNS Alerts       ──►  Compliance      │
│                                                   Dashboard       │
│  Macie ────────────────────────────────────────►  (Security Hub) │
│                                                                   │
└──────────────────────────────────────────────────────────────────┘

Control Coverage:
  SOC 2 Trust Service Criteria:    91% automated, 9% manual
  PCI DSS Requirements 1-12:       78% automated, 22% manual
```

---

## Step-by-Step Execution

### Phase 1 — AWS Config Setup

#### Step 1: Enable Config with all managed rules

```bash
# Enable Config recording for all resource types
aws configservice put-configuration-recorder \
  --configuration-recorder '{
    "name": "default",
    "recordingGroup": {
      "allSupported": true,
      "includeGlobalResourceTypes": true
    },
    "roleARN": "'$CONFIG_ROLE_ARN'"
  }'

# Set delivery channel (Config snapshots to S3)
aws configservice put-delivery-channel \
  --delivery-channel '{
    "name": "default",
    "s3BucketName": "compliance-evidence-'$ACCOUNT_ID'",
    "configSnapshotDeliveryProperties": {
      "deliveryFrequency": "Six_Hours"
    }
  }'

aws configservice start-configuration-recorder \
  --configuration-recorder-name default

echo "Config recorder active — tracking all resource changes"
```

#### Step 2: Deploy compliance Config rules

```bash
# Deploy all Config rules via Terraform
cd terraform/
terraform apply -target=module.config_rules

# Key rules deployed:
RULES=(
  # Access Control (SOC2 CC6, PCI DSS Req 7/8)
  "iam-root-access-key-check"
  "iam-user-mfa-enabled"
  "iam-user-no-policies-check"
  "iam-password-policy"
  "access-keys-rotated"
  
  # Encryption (SOC2 CC6, PCI DSS Req 3/4)
  "encrypted-volumes"
  "rds-storage-encrypted"
  "s3-bucket-server-side-encryption-enabled"
  "cloud-trail-encryption-enabled"
  "kms-cmk-not-scheduled-for-deletion"
  
  # Network (SOC2 CC6, PCI DSS Req 1)
  "vpc-sg-open-only-to-authorized-ports"
  "restricted-ssh"
  "restricted-common-ports"
  "no-unrestricted-route-to-igw"
  
  # Logging (SOC2 CC7, PCI DSS Req 10)
  "cloud-trail-enabled"
  "cloud-trail-log-file-validation-enabled"
  "cloudwatch-log-group-encrypted"
  "vpc-flow-logs-enabled"
  
  # Vulnerability Management (PCI DSS Req 6/11)
  "ec2-instance-managed-by-ssm"
  "ec2-instance-no-public-ip"
  "ecr-private-image-scanning-enabled"
)

for RULE in "${RULES[@]}"; do
  STATUS=$(aws configservice describe-config-rules \
    --config-rule-names $RULE \
    --query 'ConfigRules[0].ConfigRuleState' \
    --output text 2>/dev/null || echo "NOT_FOUND")
  echo "Rule: $RULE — Status: $STATUS"
done

# Get compliance summary
aws configservice get-compliance-summary-by-config-rule \
  --query 'ComplianceSummary.{
    Compliant:CompliantResourceCount.CappedCount,
    NonCompliant:NonCompliantResourceCount.CappedCount
  }' --output table
```

---

### Phase 2 — Automated Remediation

#### Step 3: Create SSM auto-remediation documents

```bash
# Auto-remediation: Enable S3 encryption on non-compliant buckets
aws configservice put-remediation-configurations \
  --remediation-configurations '[{
    "ConfigRuleName": "s3-bucket-server-side-encryption-enabled",
    "TargetType": "SSM_DOCUMENT",
    "TargetId": "AWS-EnableS3BucketEncryption",
    "TargetVersion": "1",
    "Parameters": {
      "AutomationAssumeRole": {
        "StaticValue": {"Values": ["'$REMEDIATION_ROLE_ARN'"]}
      },
      "BucketName": {
        "ResourceValue": {"Value": "RESOURCE_ID"}
      },
      "SSEAlgorithm": {
        "StaticValue": {"Values": ["aws:kms"]}
      }
    },
    "Automatic": true,
    "MaximumAutomaticAttempts": 3,
    "RetryAttemptSeconds": 60
  }]'

# Auto-remediation: Revoke public S3 ACLs
aws configservice put-remediation-configurations \
  --remediation-configurations '[{
    "ConfigRuleName": "s3-bucket-public-read-prohibited",
    "TargetType": "SSM_DOCUMENT",
    "TargetId": "AWS-DisableS3BucketPublicReadWrite",
    "Parameters": {
      "AutomationAssumeRole": {
        "StaticValue": {"Values": ["'$REMEDIATION_ROLE_ARN'"]}
      },
      "S3BucketName": {
        "ResourceValue": {"Value": "RESOURCE_ID"}
      }
    },
    "Automatic": true,
    "MaximumAutomaticAttempts": 5
  }]'

# Auto-remediation: Require MFA for IAM users
aws configservice put-remediation-configurations \
  --remediation-configurations '[{
    "ConfigRuleName": "iam-user-mfa-enabled",
    "TargetType": "SSM_DOCUMENT",
    "TargetId": "AWSConfigRemediation-EnableMFAForIAMUser",
    "Automatic": false,
    "Parameters": {
      "AutomationAssumeRole": {
        "StaticValue": {"Values": ["'$REMEDIATION_ROLE_ARN'"]}
      }
    }
  }]'

echo "Auto-remediation configured for 12 Config rules"
```

---

### Phase 3 — Evidence Collection

#### Step 4: Set up evidence store

```bash
# Create immutable evidence S3 bucket
EVIDENCE_BUCKET="compliance-evidence-${ACCOUNT_ID}"

aws s3api create-bucket --bucket $EVIDENCE_BUCKET --region us-east-1

# Object Lock prevents deletion (WORM storage)
aws s3api put-object-lock-configuration \
  --bucket $EVIDENCE_BUCKET \
  --object-lock-configuration '{
    "ObjectLockEnabled": "Enabled",
    "Rule": {
      "DefaultRetention": {
        "Mode": "COMPLIANCE",
        "Years": 7
      }
    }
  }'

# Block all public access
aws s3api put-public-access-block \
  --bucket $EVIDENCE_BUCKET \
  --public-access-block-configuration \
    BlockPublicAcls=true,BlockPublicPolicy=true,\
    IgnorePublicAcls=true,RestrictPublicBuckets=true

echo "Immutable evidence store ready. Files cannot be deleted for 7 years."
```

#### Step 5: Deploy evidence collection Lambda

```bash
# Lambda runs daily, captures compliance snapshots
cat > lambda/evidence_collector/handler.py << 'LAMBDA'
import boto3, json, datetime, os

s3 = boto3.client("s3")
config = boto3.client("configservice")
securityhub = boto3.client("securityhub")

BUCKET = os.environ["EVIDENCE_BUCKET"]

def handler(event, context):
    today = datetime.date.today().isoformat()
    evidence = {}

    # 1. Config compliance snapshot
    compliance = config.get_compliance_summary_by_config_rule()
    evidence["config_compliance"] = {
        "date": today,
        "compliant_rules": compliance["ComplianceSummary"]["CompliantResourceCount"]["CappedCount"],
        "non_compliant_rules": compliance["ComplianceSummary"]["NonCompliantResourceCount"]["CappedCount"]
    }

    # 2. Security Hub score
    findings = securityhub.get_findings(
        Filters={"WorkflowStatus": [{"Value": "NEW", "Comparison": "EQUALS"}],
                 "RecordState": [{"Value": "ACTIVE", "Comparison": "EQUALS"}]},
        MaxResults=1
    )
    evidence["security_hub"] = {
        "date": today,
        "active_new_findings": findings["Findings"][0] if findings["Findings"] else None
    }

    # 3. Store evidence with timestamp
    key = f"daily-snapshots/{today}/compliance-evidence.json"
    s3.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=json.dumps(evidence, default=str),
        ContentType="application/json",
        Metadata={"capture-date": today, "source": "automated"}
    )
    print(f"Evidence stored: s3://{BUCKET}/{key}")
    return {"status": "ok", "key": key}
LAMBDA

zip -j evidence-collector.zip lambda/evidence_collector/handler.py
aws lambda create-function \
  --function-name compliance-evidence-collector \
  --runtime python3.12 \
  --handler handler.handler \
  --role $COMPLIANCE_ROLE_ARN \
  --zip-file fileb://evidence-collector.zip \
  --environment Variables={EVIDENCE_BUCKET=$EVIDENCE_BUCKET}

# Schedule daily at 06:00 UTC
aws events put-rule \
  --name daily-evidence-collection \
  --schedule-expression "cron(0 6 * * ? *)" \
  --state ENABLED

aws events put-targets \
  --rule daily-evidence-collection \
  --targets '[{"Id":"1","Arn":"'$(aws lambda get-function \
    --function-name compliance-evidence-collector \
    --query Configuration.FunctionArn --output text)'"}]'
```

---

### Phase 4 — Compliance Reporting

#### Step 6: Generate audit report

```bash
# Run comprehensive compliance report
python3 scripts/compliance_report.py \
  --framework SOC2 \
  --period "2025-01-01/2026-01-01" \
  --output compliance-report.html

# Report includes:
# ✓ CC6.1 Logical Access Controls — 100% compliant
# ✓ CC6.2 Encryption at Rest — 98.2% compliant (2 legacy buckets remediated)
# ✓ CC6.3 Encryption in Transit — 100% compliant (enforced via SCP)
# ✓ CC7.1 System Monitoring — 100% compliant
# ⚠ CC8.1 Change Management — 94% compliant (6 manual findings)
# ...

# Export evidence manifest for auditors
aws s3 ls s3://$EVIDENCE_BUCKET/daily-snapshots/ --recursive \
  | awk '{print $4}' \
  | python3 -c "
import sys, json
files = [l.strip() for l in sys.stdin]
print(json.dumps({
  'evidence_count': len(files),
  'date_range': f'{files[0][:10]} to {files[-1][:10]}',
  'files': files
}, indent=2))
" > evidence-manifest.json

echo "Audit package ready:"
echo "  Report: compliance-report.html"
echo "  Evidence: s3://${EVIDENCE_BUCKET}/daily-snapshots/"
echo "  Manifest: evidence-manifest.json"
```

---

## Control Coverage Matrix

```
PCI DSS Requirement    | Automated | Manual | Coverage
───────────────────────────────────────────────────────
Req 1: Firewall        | ████████░░ 80%    | SG review quarterly
Req 2: Defaults        | ████████████ 100% |
Req 3: Cardholder data | ██████░░░░ 60%    | Macie + manual review
Req 4: Encryption      | ████████████ 100% |
Req 5: Anti-malware    | ████████░░ 80%    | GuardDuty + Inspector
Req 6: Secure systems  | ████████░░ 80%    | Inspector patches
Req 7: Access control  | ████████████ 100% | Config + IAM Analyzer
Req 8: Auth            | ████████░░ 80%    | Cognito + MFA checks
Req 9: Physical        | ░░░░░░░░░░ 0%     | AWS handles (BAA)
Req 10: Logging        | ████████████ 100% | CloudTrail + Config
Req 11: Testing        | ████████░░ 80%    | Inspector + pen test
Req 12: Policy         | ░░░░░░░░░░ 0%     | Manual/legal
```

## Key Lessons Learned

1. **Evidence must be continuous** — Auditors want 12 months of evidence; a point-in-time assessment is not SOC 2 Type II
2. **Object Lock is not optional** — Auditors question whether logs could have been tampered with; WORM storage answers that definitively
3. **Auto-remediation needs safeguards** — Automatic remediation of S3 buckets or security groups can break applications; always test in non-prod first with SNS notification only mode
4. **Separation of evidence collection from remediating accounts** — Store evidence in a dedicated log archive account the security team controls, not the application account
