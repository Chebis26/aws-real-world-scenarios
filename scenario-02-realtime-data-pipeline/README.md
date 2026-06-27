# Scenario 02 — Real-Time Data Pipeline (10M Events/Day)

**Complexity:** ⭐⭐⭐⭐ | **Estimated Monthly Cost:** $2,000–$4,000 | **Time to Deploy:** 3–4 hours

## Business Problem

A SaaS company collects 10 million user events per day (clicks, purchases, page views) from a web/mobile app. The data science team needs events in a queryable data lake within 5 minutes of occurrence. The analytics team needs dashboards that reflect the last 15 minutes of activity. The current batch ETL runs nightly and is 12 hours stale.

---

## Architecture Diagram

```
Mobile/Web Apps (10M events/day)
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│              API Gateway (REST + WebSocket)                  │
│              Cognito auth + WAF + throttling                 │
└──────────────────────┬──────────────────────────────────────┘
                       │
         ┌─────────────▼─────────────┐
         │    Kinesis Data Streams    │
         │    4 shards × 1MB/s       │
         │    retention: 24 hours     │
         └──┬────────────────────┬───┘
            │                    │
     ┌──────▼──────┐      ┌──────▼──────────────────────┐
     │   Lambda    │      │  Kinesis Data Firehose       │
     │  (real-time)│      │  buffer: 60s / 128MB         │
     │  • validate │      │  transform: Lambda           │
     │  • enrich   │      │  format: Parquet             │
     │  • route    │      └──────────────┬───────────────┘
     └──┬──────────┘                     │
        │                                │
   ┌────▼─────┐              ┌───────────▼───────────────┐
   │DynamoDB  │              │         S3 Data Lake       │
   │real-time │              │  s3://data-lake/           │
   │counters  │              │  ├── raw/year/month/day/   │
   │(15-min   │              │  ├── enriched/             │
   │ windows) │              │  └── aggregated/           │
   └────┬─────┘              └───────────┬───────────────┘
        │                                │
   ┌────▼────────────┐       ┌───────────▼───────────────┐
   │  ElastiCache    │       │    AWS Glue ETL Jobs       │
   │  live metrics   │       │  • hourly enrichment       │
   │  dashboard feed │       │  • schema inference        │
   └─────────────────┘       │  • partition management    │
                             └───────────┬───────────────┘
                                         │
                             ┌───────────▼───────────────┐
                             │      Amazon Athena         │
                             │  SQL queries on S3 Parquet │
                             │  Glue Data Catalog         │
                             └───────────┬───────────────┘
                                         │
                             ┌───────────▼───────────────┐
                             │    Amazon QuickSight       │
                             │  business dashboards       │
                             │  SPICE refresh: 15 min     │
                             └───────────────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — Kinesis Stream Setup

#### Step 1: Create Kinesis Data Stream

```bash
# Calculate shard count: 10M events/day = ~116 events/sec
# Each event ~500 bytes = ~58KB/sec
# 1 shard handles 1MB/sec, 1000 records/sec
# Use 4 shards for headroom

aws kinesis create-stream \
  --stream-name ecommerce-events \
  --shard-count 4 \
  --region us-east-1

# Wait for stream to be active
aws kinesis wait stream-exists --stream-name ecommerce-events

# Enable enhanced monitoring
aws kinesis enable-enhanced-monitoring \
  --stream-name ecommerce-events \
  --shard-level-metrics \
    IncomingBytes IncomingRecords \
    OutgoingBytes OutgoingRecords \
    ReadProvisionedThroughputExceeded \
    WriteProvisionedThroughputExceeded \
    IteratorAgeMilliseconds

echo "Kinesis stream ready with enhanced monitoring"

# Set retention to 24 hours (default) or extend to 7 days for replay
aws kinesis increase-stream-retention-period \
  --stream-name ecommerce-events \
  --retention-period-hours 168  # 7 days
```

#### Step 2: Test event ingestion

```bash
# Send test events
python3 scripts/event_producer.py --count 1000 --rate 100

# Check stream metrics
aws cloudwatch get-metric-statistics \
  --namespace AWS/Kinesis \
  --metric-name IncomingRecords \
  --dimensions Name=StreamName,Value=ecommerce-events \
  --start-time $(date -u -d '5 minutes ago' +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 60 \
  --statistics Sum \
  --query 'Datapoints[*].[Timestamp,Sum]' \
  --output table
```

---

### Phase 2 — Lambda Processing

#### Step 3: Deploy event processor Lambda

```bash
cd terraform/
terraform apply -target=module.lambda_processor

# Verify Lambda trigger
FUNCTION_ARN=$(aws lambda get-function \
  --function-name event-processor \
  --query 'Configuration.FunctionArn' --output text)

# Create Kinesis trigger
aws lambda create-event-source-mapping \
  --function-name event-processor \
  --event-source-arn $(aws kinesis describe-stream \
    --stream-name ecommerce-events \
    --query 'StreamDescription.StreamARN' --output text) \
  --batch-size 100 \
  --starting-position LATEST \
  --bisect-batch-on-function-error \
  --maximum-retry-attempts 3 \
  --destination-config '{"OnFailure":{"Destination":"'$DLQ_ARN'"}}'

echo "Lambda trigger configured. Batch size: 100 records"
```

#### Step 4: Monitor Lambda processing

```bash
# Watch Lambda metrics (real-time)
watch -n 5 'aws cloudwatch get-metric-statistics \
  --namespace AWS/Lambda \
  --metric-name Invocations \
  --dimensions Name=FunctionName,Value=event-processor \
  --start-time $(date -u -d "1 minute ago" +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 60 \
  --statistics Sum \
  --query "Datapoints[0].Sum"'

# Check iterator age (how far behind are we?)
aws cloudwatch get-metric-statistics \
  --namespace AWS/Kinesis \
  --metric-name GetRecords.IteratorAgeMilliseconds \
  --dimensions Name=StreamName,Value=ecommerce-events \
  --start-time $(date -u -d '5 minutes ago' +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 60 \
  --statistics Maximum \
  --query 'Datapoints[-1].Maximum'
# Target: < 30000 (30 seconds behind)
```

---

### Phase 3 — S3 Data Lake

#### Step 5: Create data lake structure

```bash
BUCKET="ecommerce-data-lake-${ACCOUNT_ID}"

# Create bucket with lifecycle tiers
aws s3api create-bucket --bucket $BUCKET --region us-east-1
aws s3api put-bucket-versioning --bucket $BUCKET \
  --versioning-configuration Status=Enabled

# Apply lifecycle policy: raw → IA after 30 days → Glacier after 90 days
aws s3api put-bucket-lifecycle-configuration \
  --bucket $BUCKET \
  --lifecycle-configuration file://terraform/s3-lifecycle.json

# Block all public access
aws s3api put-public-access-block \
  --bucket $BUCKET \
  --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,\
BlockPublicPolicy=true,RestrictPublicBuckets=true

echo "Data lake bucket: s3://$BUCKET"
```

#### Step 6: Deploy Kinesis Firehose to S3

```bash
# Create Firehose delivery stream
aws firehose create-delivery-stream \
  --delivery-stream-name ecommerce-events-to-s3 \
  --delivery-stream-type KinesisStreamAsSource \
  --kinesis-stream-source-configuration \
    KinesisStreamARN=$(aws kinesis describe-stream \
      --stream-name ecommerce-events \
      --query 'StreamDescription.StreamARN' --output text),\
    RoleARN=$FIREHOSE_ROLE_ARN \
  --extended-s3-destination-configuration \
    RoleARN=$FIREHOSE_ROLE_ARN,\
    BucketARN=arn:aws:s3:::$BUCKET,\
    Prefix="raw/year=!{timestamp:yyyy}/month=!{timestamp:MM}/day=!{timestamp:dd}/hour=!{timestamp:HH}/",\
    ErrorOutputPrefix="errors/!{firehose:error-output-type}/year=!{timestamp:yyyy}/",\
    BufferingHints="{SizeInMBs=128,IntervalInSeconds=60}",\
    CompressionFormat=GZIP,\
    ProcessingConfiguration="{Enabled=true,Processors=[{Type=Lambda,Parameters=[{ParameterName=LambdaArn,ParameterValue=$TRANSFORM_LAMBDA_ARN}]}]}"

echo "Firehose delivering to S3 with 60-second buffering"
```

---

### Phase 4 — Glue Catalog and Athena

#### Step 7: Create Glue catalog and crawler

```bash
# Create Glue database
aws glue create-database \
  --database-input '{"Name":"ecommerce_events","Description":"E-commerce event data lake"}'

# Create crawler for raw events
aws glue create-crawler \
  --name ecommerce-raw-crawler \
  --role $GLUE_ROLE_ARN \
  --database-name ecommerce_events \
  --targets "S3Targets=[{Path=s3://$BUCKET/raw/}]" \
  --schema-change-policy '{"UpdateBehavior":"UPDATE_IN_DATABASE","DeleteBehavior":"DEPRECATE_IN_DATABASE"}' \
  --schedule "cron(0 * * * ? *)"  # hourly

# Run crawler immediately to discover schema
aws glue start-crawler --name ecommerce-raw-crawler

# Wait for completion
while true; do
  STATUS=$(aws glue get-crawler --name ecommerce-raw-crawler \
    --query 'Crawler.State' --output text)
  echo "Crawler status: $STATUS"
  [[ "$STATUS" == "READY" ]] && break
  sleep 30
done

echo "Schema discovered. Running Athena query to validate..."
```

#### Step 8: Validate with Athena

```bash
# Create Athena workgroup with cost controls
aws athena create-work-group \
  --name ecommerce-analytics \
  --configuration '{
    "ResultConfiguration": {
      "OutputLocation": "s3://'$BUCKET'/athena-results/"
    },
    "EnforceWorkGroupConfiguration": true,
    "BytesScannedCutoffPerQuery": 10737418240,
    "PublishCloudWatchMetricsEnabled": true
  }'

# Run validation query
QUERY_ID=$(aws athena start-query-execution \
  --query-string "
    SELECT
      event_type,
      COUNT(*) as event_count,
      COUNT(DISTINCT user_id) as unique_users,
      MIN(event_timestamp) as first_event,
      MAX(event_timestamp) as last_event
    FROM ecommerce_events.raw
    WHERE year='$(date +%Y)' AND month='$(date +%m)' AND day='$(date +%d)'
    GROUP BY event_type
    ORDER BY event_count DESC
    LIMIT 20
  " \
  --work-group ecommerce-analytics \
  --query 'QueryExecutionId' --output text)

# Wait for results
aws athena wait query-successful --query-execution-id $QUERY_ID
aws athena get-query-results --query-execution-id $QUERY_ID \
  --query 'ResultSet.Rows[*].Data[*].VarCharValue' --output table
```

---

### Phase 5 — QuickSight Dashboard

#### Step 9: Connect QuickSight to Athena

```bash
# Create QuickSight data source
aws quicksight create-data-source \
  --aws-account-id $ACCOUNT_ID \
  --data-source-id ecommerce-athena \
  --name "E-Commerce Events" \
  --type ATHENA \
  --data-source-parameters '{"AthenaParameters":{"WorkGroup":"ecommerce-analytics"}}' \
  --permissions '[{"Principal":"arn:aws:quicksight:'$REGION':'$ACCOUNT_ID':user/default/admin","Actions":["quicksight:DescribeDataSource","quicksight:DescribeDataSourcePermissions","quicksight:PassDataSource"]}]'

echo "QuickSight connected to Athena. Create dashboards in the QuickSight console."
echo "https://${REGION}.quicksight.aws.amazon.com/sn/start"
```

#### Step 10: Set up SPICE refresh

```bash
# Configure SPICE auto-refresh every 15 minutes
aws quicksight create-refresh-schedule \
  --aws-account-id $ACCOUNT_ID \
  --data-set-id ecommerce-events-dataset \
  --schedule '{
    "ScheduleId": "15-minute-refresh",
    "ScheduleFrequency": {
      "Interval": "MINUTE15"
    },
    "RefreshType": "INCREMENTAL_REFRESH",
    "StartAfterDateTime": "'$(date -u +%Y-%m-%dT%H:%M:%S)'"
  }'

echo "SPICE refreshing every 15 minutes. Dashboards will reflect near-real-time data."
```

---

## Validation Checklist

- [ ] Kinesis stream receiving > 100 events/sec
- [ ] Lambda iterator age < 30 seconds
- [ ] S3 objects appearing in `raw/` prefix every 60 seconds
- [ ] Glue crawler discovering partitions hourly
- [ ] Athena query returns results for today's data
- [ ] QuickSight dashboard showing last 15 minutes of events
- [ ] DLQ is empty (no failed Lambda invocations)
- [ ] CloudWatch alarms set on IteratorAge and DLQ depth

## Estimated Monthly Cost

| Service | Cost |
|---------|------|
| Kinesis (4 shards) | $175 |
| Lambda invocations | $50 |
| Kinesis Firehose | $90 |
| S3 (1TB/month) | $23 |
| Glue ETL (100 DPU-hours) | $440 |
| Athena (10TB scanned) | $50 |
| QuickSight (10 users) | $300 |
| **Total** | **~$1,130** |

## Key Lessons Learned

1. **Shard splitting** — Monitor `IncomingRecords` and split shards proactively; resharding during a traffic spike is risky
2. **Parquet over JSON** — Parquet reduces Athena query costs by 85% and query time by 90% for columnar queries
3. **Partition projection** — Use Athena partition projection instead of Glue crawler for high-volume partitioned tables; 100x faster metadata lookup
4. **Lambda batch size** — Start with 100; too large means longer retries on failure, too small means unnecessary invocations
