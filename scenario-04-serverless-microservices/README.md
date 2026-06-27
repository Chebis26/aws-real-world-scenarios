# Scenario 04 — Serverless Microservices API at Scale

**Complexity:** ⭐⭐⭐⭐ | **Estimated Monthly Cost:** $800–$2,000 | **Time to Deploy:** 3–4 hours

## Business Problem

A startup needs to go from zero to a production API handling 50,000 requests/minute without managing servers, with per-service independent deployments, event-driven inter-service communication, and costs that scale to zero when traffic drops.

---

## Architecture Diagram

```
  Clients (mobile, web, partners)
         │
         ▼
┌────────────────────────────────────────────────────────────────┐
│              API Gateway (HTTP API)                            │
│  • JWT auth via Cognito                                        │
│  • Rate limiting: 10k req/sec per IP                          │
│  • WAF: OWASP rules + IP reputation                           │
│  • Usage plans for partner APIs                               │
└──────┬─────────────┬──────────────┬──────────────┬────────────┘
       │             │              │              │
  /orders       /catalog       /users         /payments
       │             │              │              │
  ┌────▼──┐     ┌────▼──┐     ┌────▼──┐     ┌────▼──┐
  │Lambda │     │Lambda │     │Lambda │     │Lambda │
  │orders │     │catalog│     │users  │     │payment│
  │fn     │     │fn     │     │fn     │     │fn     │
  └────┬──┘     └────┬──┘     └────┬──┘     └───┬───┘
       │             │              │              │
       │    ┌────────┘              │              │
       │    │   ┌───────────────────┘              │
       ▼    ▼   ▼                                  ▼
  ┌─────────────────────┐               ┌──────────────────┐
  │    DynamoDB          │               │  Stripe (ext.)   │
  │  orders table       │               │  via Lambda       │
  │  catalog table      │               │  VPC endpoint     │
  │  users table        │               └──────────────────┘
  └─────────────────────┘
         │
         ▼
  ┌─────────────────────────────────────────────────────────┐
  │               EventBridge (event bus)                    │
  │  order.created → inventory.reserve, email.send           │
  │  payment.failed → order.cancel, notification.send        │
  │  user.registered → welcome.email, crm.sync               │
  └──────┬────────────────────────────────────────┬──────────┘
         │                                        │
  ┌──────▼──────┐                        ┌────────▼────────┐
  │ SQS Queue   │                        │   Lambda        │
  │ (dead-letter│                        │  subscribers    │
  │  + retry)   │                        │  (async work)   │
  └─────────────┘                        └─────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — API Gateway + Auth

#### Step 1: Create Cognito User Pool

```bash
# Create user pool
USER_POOL_ID=$(aws cognito-idp create-user-pool \
  --pool-name ecommerce-users \
  --policies '{"PasswordPolicy":{"MinimumLength":12,"RequireUppercase":true,"RequireNumbers":true,"RequireSymbols":true}}' \
  --mfa-configuration OPTIONAL \
  --auto-verified-attributes email \
  --schema '[{"Name":"email","Required":true,"Mutable":true},{"Name":"custom:tenant_id","Required":false,"Mutable":true}]' \
  --query 'UserPool.Id' --output text)

# Create app client (for API auth)
CLIENT_ID=$(aws cognito-idp create-user-pool-client \
  --user-pool-id $USER_POOL_ID \
  --client-name ecommerce-api-client \
  --explicit-auth-flows ALLOW_USER_SRP_AUTH ALLOW_REFRESH_TOKEN_AUTH \
  --supported-identity-providers COGNITO \
  --access-token-validity 1 \
  --id-token-validity 1 \
  --token-validity-units AccessToken=hours,IdToken=hours \
  --query 'UserPoolClient.ClientId' --output text)

echo "Cognito User Pool: $USER_POOL_ID"
echo "App Client: $CLIENT_ID"
```

#### Step 2: Create HTTP API Gateway

```bash
# Create HTTP API
API_ID=$(aws apigatewayv2 create-api \
  --name ecommerce-api \
  --protocol-type HTTP \
  --cors-configuration \
    AllowOrigins='["https://mystore.com"]',\
    AllowMethods='["GET","POST","PUT","DELETE"]',\
    AllowHeaders='["Authorization","Content-Type"]' \
  --query 'ApiId' --output text)

# Create JWT authorizer
AUTHORIZER_ID=$(aws apigatewayv2 create-authorizer \
  --api-id $API_ID \
  --authorizer-type JWT \
  --identity-source '$request.header.Authorization' \
  --name cognito-authorizer \
  --jwt-configuration \
    Audience=$CLIENT_ID,\
    Issuer=https://cognito-idp.us-east-1.amazonaws.com/$USER_POOL_ID \
  --query 'AuthorizerId' --output text)

echo "API ID: $API_ID | Authorizer: $AUTHORIZER_ID"
```

---

### Phase 2 — Lambda Functions

#### Step 3: Deploy Lambda functions with SAM

```bash
# Deploy all Lambda functions
sam build
sam deploy \
  --stack-name ecommerce-serverless \
  --s3-bucket $DEPLOYMENT_BUCKET \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    UserPoolId=$USER_POOL_ID \
    UserPoolClientId=$CLIENT_ID \
    Environment=production \
  --confirm-changeset \
  --resolve-s3

# Verify all functions deployed
aws lambda list-functions \
  --query 'Functions[?starts_with(FunctionName,`ecommerce`)].{Name:FunctionName,Runtime:Runtime,Memory:MemorySize}' \
  --output table
```

#### Step 4: Configure Lambda concurrency

```bash
# Set reserved concurrency to prevent runaway costs
# and ensure fair resource distribution

FUNCTIONS=("orders" "catalog" "users" "payments" "notifications")
CONCURRENCY=100  # per function

for FN in "${FUNCTIONS[@]}"; do
  aws lambda put-function-concurrency \
    --function-name ecommerce-$FN \
    --reserved-concurrent-executions $CONCURRENCY
  echo "Set $FN concurrency: $CONCURRENCY"
done

# Enable provisioned concurrency for latency-sensitive functions
aws lambda put-provisioned-concurrency-config \
  --function-name ecommerce-payments \
  --qualifier production \
  --provisioned-concurrent-executions 10
echo "Provisioned concurrency: 10 warm instances for payments Lambda"
```

---

### Phase 3 — DynamoDB Design

#### Step 5: Create DynamoDB tables with single-table design

```bash
# Single table for orders service (DynamoDB single-table pattern)
aws dynamodb create-table \
  --table-name ecommerce-orders \
  --attribute-definitions \
    AttributeName=PK,AttributeType=S \
    AttributeName=SK,AttributeType=S \
    AttributeName=GSI1PK,AttributeType=S \
    AttributeName=GSI1SK,AttributeType=S \
  --key-schema \
    AttributeName=PK,KeyType=HASH \
    AttributeName=SK,KeyType=RANGE \
  --global-secondary-indexes '[
    {
      "IndexName": "GSI1",
      "KeySchema": [
        {"AttributeName":"GSI1PK","KeyType":"HASH"},
        {"AttributeName":"GSI1SK","KeyType":"RANGE"}
      ],
      "Projection": {"ProjectionType":"ALL"}
    }
  ]' \
  --billing-mode PAY_PER_REQUEST \
  --stream-specification StreamEnabled=true,StreamViewType=NEW_AND_OLD_IMAGES \
  --sse-specification Enabled=true \
  --point-in-time-recovery-specification PointInTimeRecoveryEnabled=true

# Access patterns enabled:
# PK=ORDER#123, SK=ORDER#123  → get order by ID
# PK=USER#456, SK=ORDER#*     → get all orders for user (GSI1)
# PK=STATUS#PENDING, SK=DATE#*→ get pending orders by date

echo "DynamoDB table with single-table design created"
```

---

### Phase 4 — EventBridge

#### Step 6: Create event bus and rules

```bash
# Create custom event bus
BUS_ARN=$(aws events create-event-bus \
  --name ecommerce-events \
  --query 'EventBusArn' --output text)

# Rule: order.created → trigger inventory reservation
aws events put-rule \
  --name order-created-to-inventory \
  --event-bus-name ecommerce-events \
  --event-pattern '{"source":["ecommerce.orders"],"detail-type":["OrderCreated"]}' \
  --state ENABLED

# Target: inventory Lambda
aws events put-targets \
  --rule order-created-to-inventory \
  --event-bus-name ecommerce-events \
  --targets '[{
    "Id": "inventory-lambda",
    "Arn": "'$(aws lambda get-function --function-name ecommerce-inventory \
      --query Configuration.FunctionArn --output text)'",
    "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
    "DeadLetterConfig": {"Arn": "'$DLQ_ARN'"}
  }]'

# Rule: payment.failed → cancel order
aws events put-rule \
  --name payment-failed-to-cancel \
  --event-bus-name ecommerce-events \
  --event-pattern '{"source":["ecommerce.payments"],"detail-type":["PaymentFailed"]}' \
  --state ENABLED

echo "EventBridge rules configured for async event flow"
```

#### Step 7: Send test event and trace flow

```bash
# Publish test event
aws events put-events \
  --entries '[{
    "Source": "ecommerce.orders",
    "DetailType": "OrderCreated",
    "Detail": "{\"orderId\":\"ORD-001\",\"userId\":\"USR-456\",\"amount\":99.99,\"items\":[{\"sku\":\"PROD-123\",\"qty\":2}]}",
    "EventBusName": "ecommerce-events"
  }]'

# Trace event through the system
sleep 5

# Check Lambda was invoked
aws logs filter-log-events \
  --log-group-name /aws/lambda/ecommerce-inventory \
  --filter-pattern "ORD-001" \
  --start-time $(date -d '2 minutes ago' +%s000) \
  --query 'events[*].message' \
  --output text

# Check DLQ depth (should be 0)
aws sqs get-queue-attributes \
  --queue-url $DLQ_URL \
  --attribute-names ApproximateNumberOfMessages \
  --query 'Attributes.ApproximateNumberOfMessages'
```

---

### Phase 5 — Monitoring and Load Testing

#### Step 8: Set up X-Ray tracing

```bash
# Enable X-Ray on all Lambda functions
for FN in orders catalog users payments inventory notifications; do
  aws lambda update-function-configuration \
    --function-name ecommerce-$FN \
    --tracing-config Mode=Active
done

# View service map in X-Ray console
echo "X-Ray service map: https://console.aws.amazon.com/xray/home#/service-map"
```

#### Step 9: Load test the API

```bash
# Install artillery
npm install -g artillery

# Run load test: ramp from 100 to 1000 req/sec over 5 minutes
cat > load-test.yaml << 'EOF'
config:
  target: "https://{{ api_id }}.execute-api.us-east-1.amazonaws.com"
  phases:
    - duration: 60
      arrivalRate: 100
      name: "Warm up"
    - duration: 180
      arrivalRate: 100
      rampTo: 1000
      name: "Ramp up"
    - duration: 60
      arrivalRate: 1000
      name: "Sustained load"
scenarios:
  - name: "Browse and order"
    flow:
      - get:
          url: "/catalog?category=electronics"
          headers:
            Authorization: "Bearer {{ token }}"
      - post:
          url: "/orders"
          json:
            items:
              - sku: "PROD-123"
                qty: 1
EOF

artillery run load-test.yaml --output results.json
artillery report results.json

# Expected: p99 < 500ms, error rate < 0.1%
```

#### Step 10: Set alarms

```bash
# Lambda error rate alarm
aws cloudwatch put-metric-alarm \
  --alarm-name ecommerce-lambda-errors \
  --namespace AWS/Lambda \
  --metric-name Errors \
  --dimensions Name=FunctionName,Value=ecommerce-orders \
  --period 60 \
  --evaluation-periods 3 \
  --statistic Sum \
  --threshold 10 \
  --comparison-operator GreaterThanThreshold \
  --alarm-actions $SNS_TOPIC_ARN

# API Gateway 5xx alarm
aws cloudwatch put-metric-alarm \
  --alarm-name ecommerce-api-5xx \
  --namespace AWS/ApiGateway \
  --metric-name 5XXError \
  --dimensions Name=ApiId,Value=$API_ID \
  --period 60 \
  --evaluation-periods 2 \
  --statistic Sum \
  --threshold 5 \
  --comparison-operator GreaterThanThreshold \
  --alarm-actions $SNS_TOPIC_ARN

echo "CloudWatch alarms configured"
```

---

## Validation Checklist

- [ ] API Gateway returning 200 on authenticated requests
- [ ] Cognito JWT auth blocking unauthenticated requests (401)
- [ ] Lambda functions all invocable
- [ ] DynamoDB read/write working via Lambda
- [ ] EventBridge routing events to correct Lambdas
- [ ] DLQ depth = 0 after load test
- [ ] X-Ray traces visible in console
- [ ] p99 latency < 500ms at 500 req/sec
- [ ] Lambda concurrency limits not being hit

## Estimated Monthly Cost (50K req/min)

| Service | Cost |
|---------|------|
| API Gateway (HTTP) | $35/million = ~$105 |
| Lambda (50K RPM) | $0.20/million = ~$60 |
| DynamoDB (on-demand) | ~$200 |
| EventBridge | $1/million = ~$3 |
| CloudWatch | $50 |
| **Total** | **~$420** |

## Key Lessons Learned

1. **Cold starts** — Use provisioned concurrency for payment Lambda; cold start > 1s kills checkout UX
2. **DynamoDB single-table design** — Design access patterns first, table structure second; changing it later is painful
3. **EventBridge vs SQS** — EventBridge for fan-out to multiple consumers; SQS for guaranteed single-consumer processing with retry
4. **Lambda timeouts** — Set timeout = 3x expected duration; too short = spurious timeouts, too long = cost explosion on stuck functions
