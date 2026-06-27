# Scenario 07 — Zero-Downtime Database Migration

**Complexity:** ⭐⭐⭐⭐ | **Estimated Monthly Cost:** $200 (migration period only) | **Time to Execute:** 2–4 weeks

## Business Problem

A company runs a legacy MySQL 5.7 database on an on-premises server with 500GB of data, 200 active connections, and zero tolerance for downtime (24/7 SaaS product). The goal: migrate to Aurora MySQL 8.0 in AWS with < 5 minutes of actual read-only mode and zero data loss.

---

## Migration Strategy: Blue-Green with DMS CDC

```
PHASE 1 (Weeks 1-2): Set up target, start full load
─────────────────────────────────────────────────────
  On-Premises MySQL 5.7 (source)          Aurora MySQL 8.0 (target)
  ┌─────────────────────────┐             ┌─────────────────────────┐
  │  500GB production data  │             │  Empty new cluster       │
  │  All writes land here   │──DMS Full──►│  Loading 500GB...        │
  │                         │    Load     │  (takes 6-8 hours)       │
  └─────────────────────────┘             └─────────────────────────┘

PHASE 2 (Day of migration): CDC catches up replication
─────────────────────────────────────────────────────
  On-Premises MySQL 5.7 (source)          Aurora MySQL 8.0 (target)
  ┌─────────────────────────┐             ┌─────────────────────────┐
  │  All writes land here   │──DMS CDC───►│  Replicating changes    │
  │                         │  (binlog)   │  Lag: < 1 second        │
  └─────────────────────────┘             └─────────────────────────┘

PHASE 3 (Cutover, < 5 min): Switch traffic
─────────────────────────────────────────────────────
  1. App enters maintenance mode (30 sec)
  2. Final DMS sync (lag = 0)
  3. App connection string → Aurora endpoint
  4. Validate (2 min)
  5. Remove maintenance mode
  ─────────────────────────────────────────────────
  Total downtime: < 5 minutes (read-only maintenance page shown)
```

---

## Step-by-Step Execution

### Phase 1 — Preparation (Week 1)

#### Step 1: Assess source database

```bash
# Run on source MySQL server
mysql -u root -p << 'EOF'
-- Check MySQL version and binlog settings
SELECT VERSION();
SHOW VARIABLES LIKE 'log_bin';           -- Must be ON for CDC
SHOW VARIABLES LIKE 'binlog_format';     -- Must be ROW
SHOW VARIABLES LIKE 'binlog_row_image';  -- Must be FULL

-- Check table sizes
SELECT
  table_schema,
  table_name,
  ROUND(data_length/1024/1024/1024, 2) AS data_gb,
  ROUND(index_length/1024/1024/1024, 2) AS index_gb
FROM information_schema.tables
WHERE table_schema NOT IN ('information_schema','mysql','performance_schema','sys')
ORDER BY data_length DESC
LIMIT 20;

-- Check for unsupported features (MyISAM tables, etc.)
SELECT table_schema, table_name, engine
FROM information_schema.tables
WHERE engine != 'InnoDB'
  AND table_schema NOT IN ('information_schema','mysql','performance_schema');
-- All tables must be InnoDB for DMS CDC

-- Count active connections
SELECT COUNT(*) FROM information_schema.processlist;
EOF
```

#### Step 2: Enable binlog on source (if not already enabled)

```bash
# On source MySQL (requires brief restart)
# Add to /etc/mysql/mysql.conf.d/mysqld.cnf:
cat >> /etc/mysql/mysql.conf.d/mysqld.cnf << 'EOF'
[mysqld]
log_bin = /var/log/mysql/mysql-bin.log
binlog_format = ROW
binlog_row_image = FULL
expire_logs_days = 7
server_id = 1
EOF

# Restart MySQL (plan this during low-traffic window)
systemctl restart mysql
echo "Binlog enabled. DMS can now perform CDC."
```

#### Step 3: Create Aurora target cluster

```bash
# Create Aurora MySQL 8.0 cluster
aws rds create-db-cluster \
  --db-cluster-identifier myapp-aurora \
  --engine aurora-mysql \
  --engine-version 8.0.mysql_aurora.3.04.1 \
  --master-username admin \
  --master-user-password $DB_PASSWORD \
  --db-subnet-group-name myapp-subnet-group \
  --vpc-security-group-ids $DB_SG_ID \
  --backup-retention-period 7 \
  --deletion-protection \
  --region us-east-1

# Add writer instance
aws rds create-db-instance \
  --db-instance-identifier myapp-aurora-writer \
  --db-cluster-identifier myapp-aurora \
  --engine aurora-mysql \
  --db-instance-class db.r6g.2xlarge \
  --region us-east-1

aws rds wait db-instance-available \
  --db-instance-identifier myapp-aurora-writer
echo "Aurora target cluster ready"
```

---

### Phase 2 — DMS Setup and Full Load

#### Step 4: Create DMS replication instance

```bash
# Create DMS subnet group
aws dms create-replication-subnet-group \
  --replication-subnet-group-identifier myapp-dms-subnet \
  --replication-subnet-group-description "DMS subnet group" \
  --subnet-ids $PRIVATE_SUBNET_1 $PRIVATE_SUBNET_2

# Create replication instance (multi-AZ for reliability)
aws dms create-replication-instance \
  --replication-instance-identifier myapp-dms \
  --replication-instance-class dms.r6i.xlarge \
  --allocated-storage 100 \
  --multi-az \
  --replication-subnet-group-identifier myapp-dms-subnet \
  --vpc-security-group-ids $DMS_SG_ID \
  --engine-version 3.5.2

aws dms wait replication-instance-available \
  --filters Name=replication-instance-id,Values=myapp-dms
echo "DMS replication instance ready"
```

#### Step 5: Create source and target endpoints

```bash
# Source endpoint (on-premises MySQL via Direct Connect or VPN)
SOURCE_EP=$(aws dms create-endpoint \
  --endpoint-identifier myapp-source-mysql \
  --endpoint-type source \
  --engine-name mysql \
  --server-name $ONPREM_MYSQL_HOST \
  --port 3306 \
  --username dms_user \
  --password $DMS_PASSWORD \
  --database-name myapp \
  --extra-connection-attributes "serverTimezone=UTC" \
  --query 'Endpoint.EndpointArn' --output text)

# Target endpoint (Aurora)
TARGET_EP=$(aws dms create-endpoint \
  --endpoint-identifier myapp-target-aurora \
  --endpoint-type target \
  --engine-name aurora \
  --server-name $AURORA_WRITER_ENDPOINT \
  --port 3306 \
  --username admin \
  --password $DB_PASSWORD \
  --database-name myapp \
  --query 'Endpoint.EndpointArn' --output text)

# Test connectivity
REPLICATION_INSTANCE_ARN=$(aws dms describe-replication-instances \
  --filters Name=replication-instance-id,Values=myapp-dms \
  --query 'ReplicationInstances[0].ReplicationInstanceArn' --output text)

aws dms test-connection \
  --replication-instance-arn $REPLICATION_INSTANCE_ARN \
  --endpoint-arn $SOURCE_EP

aws dms test-connection \
  --replication-instance-arn $REPLICATION_INSTANCE_ARN \
  --endpoint-arn $TARGET_EP
```

#### Step 6: Start full load + CDC task

```bash
TASK_ARN=$(aws dms create-replication-task \
  --replication-task-identifier myapp-migration \
  --source-endpoint-arn $SOURCE_EP \
  --target-endpoint-arn $TARGET_EP \
  --replication-instance-arn $REPLICATION_INSTANCE_ARN \
  --migration-type full-load-and-cdc \
  --table-mappings '{
    "rules": [{
      "rule-type": "selection",
      "rule-id": "1",
      "rule-name": "include-all",
      "object-locator": {
        "schema-name": "myapp",
        "table-name": "%"
      },
      "rule-action": "include"
    }]
  }' \
  --replication-task-settings '{
    "TargetMetadata": {"TargetSchema": "myapp"},
    "FullLoadSettings": {
      "TargetTablePrepMode": "DROP_AND_CREATE",
      "MaxFullLoadSubTasks": 8,
      "TransactionConsistencyTimeout": 600
    },
    "Logging": {
      "EnableLogging": true,
      "LogComponents": [
        {"Id": "SOURCE_UNLOAD","Severity": "LOGGER_SEVERITY_DEFAULT"},
        {"Id": "TARGET_LOAD","Severity": "LOGGER_SEVERITY_DEFAULT"},
        {"Id": "TASK_MANAGER","Severity": "LOGGER_SEVERITY_DEFAULT"}
      ]
    }
  }' \
  --query 'ReplicationTask.ReplicationTaskArn' --output text)

# Start the task
aws dms start-replication-task \
  --replication-task-arn $TASK_ARN \
  --start-replication-task-type start-replication

echo "DMS task started. Full load in progress (estimated 6-8 hours for 500GB)"
```

#### Step 7: Monitor progress

```bash
# Watch DMS task status
watch -n 60 'aws dms describe-replication-tasks \
  --filters Name=replication-task-id,Values=myapp-migration \
  --query "ReplicationTasks[0].{
    Status:Status,
    FullLoad:ReplicationTaskStats.FullLoadProgressPercent,
    TablesLoaded:ReplicationTaskStats.TablesLoaded,
    TablesQueued:ReplicationTaskStats.TablesQueued,
    CDCLatency:ReplicationTaskStats.CDCLatencySource
  }" --output table'

# Full load complete when:
# Status = "running" (switched to CDC)
# FullLoadProgressPercent = 100
# CDCLatency < 5 seconds
```

---

### Phase 3 — Cutover (Day of Migration)

#### Step 8: Validate data before cutover

```bash
# Run row count validation on all tables
python3 scripts/validate_migration.py \
  --source-host $ONPREM_MYSQL_HOST \
  --target-host $AURORA_WRITER_ENDPOINT \
  --database myapp

# Expected output:
# Table           Source Rows    Target Rows    Match
# users           1,234,567      1,234,567      ✓
# orders          8,923,441      8,923,441      ✓
# products        45,221         45,221         ✓
# ...
# ALL 47 TABLES MATCH — Safe to proceed with cutover
```

#### Step 9: Execute cutover (< 5 minutes)

```bash
echo "=== CUTOVER STARTING - $(date) ==="

# 1. Enable maintenance page (30 seconds to drain connections)
aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Role,Values=appserver" \
  --parameters commands='["echo MAINTENANCE_MODE=true > /etc/app/config"]'
sleep 30
echo "[1/5] Maintenance mode enabled"

# 2. Wait for CDC lag to reach 0
while true; do
  LAG=$(aws dms describe-replication-tasks \
    --filters Name=replication-task-id,Values=myapp-migration \
    --query 'ReplicationTasks[0].ReplicationTaskStats.CDCLatencySource' \
    --output text)
  echo "CDC lag: ${LAG}s"
  [[ "$LAG" -lt 5 ]] && break
  sleep 5
done
echo "[2/5] CDC lag: ${LAG}s — databases in sync"

# 3. Stop DMS task (no more replication needed)
aws dms stop-replication-task --replication-task-arn $TASK_ARN
echo "[3/5] DMS replication stopped"

# 4. Update application connection string to Aurora
aws ssm put-parameter \
  --name "/myapp/prod/DB_HOST" \
  --value $AURORA_WRITER_ENDPOINT \
  --overwrite
aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Role,Values=appserver" \
  --parameters commands='["systemctl restart myapp"]'
echo "[4/5] Application restarted with Aurora connection"

# 5. Disable maintenance mode
sleep 30
aws ssm send-command \
  --document-name "AWS-RunShellScript" \
  --targets "Key=tag:Role,Values=appserver" \
  --parameters commands='["echo MAINTENANCE_MODE=false > /etc/app/config"]'

CUTOVER_END=$(date)
echo "[5/5] Maintenance mode disabled"
echo "=== CUTOVER COMPLETE - $CUTOVER_END ==="
echo "Validate: curl https://myapp.com/health"
```

#### Step 10: Post-migration validation

```bash
# Smoke test critical paths
curl -s https://myapp.com/health | jq .
curl -s https://myapp.com/api/users/1 | jq '.id'
curl -s https://myapp.com/api/orders?limit=5 | jq 'length'

# Check Aurora connections
aws rds describe-db-clusters \
  --db-cluster-identifier myapp-aurora \
  --query 'DBClusters[0].{Status:Status,Connections:DatabaseConnections}'

# Monitor error rate for 30 minutes post-cutover
echo "Monitor CloudWatch for 30 minutes. If error rate > 1%, rollback:"
echo "  1. Update SSM param DB_HOST back to on-premises"
echo "  2. Restart app servers"
echo "  3. DMS task can restart for another attempt"
```

---

## Key Lessons Learned

1. **Run the cutover at least 3 times in staging** — Different network conditions, different data volumes; practice until it's muscle memory
2. **MyISAM tables block CDC** — Convert all MyISAM to InnoDB before starting DMS or CDC will fail silently
3. **LOB column handling** — DMS has LOB mode settings (limited/unlimited); incorrect setting causes truncation of BLOB/TEXT fields
4. **Connection pooling** — Applications using connection pools need graceful drain (wait for pool to empty) before restart, not SIGKILL
5. **Rollback window** — Keep DMS task running in reverse (Aurora → MySQL) for 72 hours post-cutover as rollback option
