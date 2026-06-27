# Scenario 06 — Production ML Platform on AWS

**Complexity:** ⭐⭐⭐⭐⭐ | **Estimated Monthly Cost:** $4,000–$8,000 | **Time to Deploy:** 5–7 hours

## Business Problem

A retail company wants to serve personalized product recommendations to 5 million users in real-time (< 50ms). Data scientists need to retrain models weekly on 2TB of transaction history. The platform must support A/B testing of models, model versioning, and automatic rollback if a new model degrades metrics.

---

## Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────────┐
│                      ML PLATFORM OVERVIEW                            │
│                                                                      │
│  DATA LAYER                 TRAINING LAYER         SERVING LAYER     │
│                                                                      │
│  S3 Data Lake               SageMaker Pipelines    SageMaker         │
│  ┌──────────────┐           ┌──────────────────┐   Endpoints          │
│  │raw events    │           │1. Data prep      │   ┌──────────────┐  │
│  │user profiles │──Glue──►  │2. Feature eng    │──►│model-v1 (80%)│  │
│  │transactions  │           │3. Train          │   │model-v2 (20%)│  │
│  │product data  │           │4. Evaluate       │   │(A/B testing) │  │
│  └──────────────┘           │5. Register       │   └──────┬───────┘  │
│                             │6. Deploy         │          │          │
│  Feature Store              └──────────────────┘          │          │
│  ┌──────────────┐                    │                     │          │
│  │Online store  │         Step       │                     │          │
│  │(DynamoDB)    │◄────── Functions   │                     │          │
│  │Offline store │        (weekly     │                     │          │
│  │(S3/Glue)     │         trigger)   │                     │          │
│  └──────────────┘                    │                     │          │
│                             Model Registry                  │          │
│                             ┌──────────────────┐           │          │
│  MONITORING                 │versioned models  │           │          │
│  ┌──────────────┐           │approval workflow │           ▼          │
│  │Model Monitor │           └──────────────────┘   API Gateway        │
│  │data drift    │                                   ┌──────────────┐  │
│  │concept drift │                                   │/recommend    │  │
│  │bias detect   │◄──────────────────────────────────│< 50ms p99   │  │
│  └──────────────┘                                   └──────────────┘  │
└─────────────────────────────────────────────────────────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — Data Infrastructure

#### Step 1: Set up Feature Store

```bash
# Create SageMaker Feature Store feature groups

# User features (online + offline)
aws sagemaker create-feature-group \
  --feature-group-name user-features \
  --record-identifier-feature-name user_id \
  --event-time-feature-name event_time \
  --feature-definitions '[
    {"FeatureName":"user_id","FeatureType":"String"},
    {"FeatureName":"age_group","FeatureType":"String"},
    {"FeatureName":"avg_order_value","FeatureType":"Fractional"},
    {"FeatureName":"purchase_frequency","FeatureType":"Fractional"},
    {"FeatureName":"preferred_category","FeatureType":"String"},
    {"FeatureName":"clv_segment","FeatureType":"String"},
    {"FeatureName":"event_time","FeatureType":"String"}
  ]' \
  --online-store-config EnableOnlineStore=true \
  --offline-store-config '{
    "S3StorageConfig": {
      "S3Uri": "s3://ml-feature-store-'$ACCOUNT_ID'/user-features"
    },
    "DataCatalogConfig": {
      "TableName": "user_features",
      "Catalog": "AwsDataCatalog",
      "Database": "ml_feature_store"
    }
  }' \
  --role-arn $SAGEMAKER_ROLE_ARN

echo "Feature Store created. Online store: real-time serving, Offline: training"
```

#### Step 2: Ingest features from Glue ETL

```bash
# Run Glue job to compute user features from transaction history
aws glue start-job-run \
  --job-name compute-user-features \
  --arguments '{
    "--input_path": "s3://ecommerce-data-lake/transactions/",
    "--feature_group_name": "user-features",
    "--lookback_days": "90"
  }'

# Monitor job
JOB_RUN_ID=$(aws glue get-job-runs \
  --job-name compute-user-features \
  --query 'JobRuns[0].Id' --output text)

aws glue get-job-run \
  --job-name compute-user-features \
  --run-id $JOB_RUN_ID \
  --query 'JobRun.{Status:JobRunState,DPUs:AllocatedCapacity,Duration:ExecutionTime}'
```

---

### Phase 2 — SageMaker Pipeline

#### Step 3: Define and run training pipeline

```python
# pipeline/training_pipeline.py
from sagemaker.workflow.pipeline import Pipeline
from sagemaker.workflow.steps import ProcessingStep, TrainingStep, TransformStep
from sagemaker.workflow.model_step import ModelStep
from sagemaker.workflow.conditions import ConditionGreaterThanOrEqualTo
from sagemaker.workflow.condition_step import ConditionStep
from sagemaker.sklearn import SKLearn
from sagemaker.xgboost import XGBoost
import sagemaker

sess = sagemaker.Session()
role = sagemaker.get_execution_role()

# Step 1: Data processing
processor = sagemaker.processing.SKLearnProcessor(
    framework_version="1.2-1",
    instance_type="ml.m5.xlarge",
    instance_count=1,
    role=role
)

data_prep_step = ProcessingStep(
    name="DataPreparation",
    processor=processor,
    inputs=[sagemaker.processing.ProcessingInput(
        source="s3://ml-feature-store/user-features",
        destination="/opt/ml/processing/input"
    )],
    outputs=[sagemaker.processing.ProcessingOutput(
        output_name="train",
        source="/opt/ml/processing/output/train"
    ),sagemaker.processing.ProcessingOutput(
        output_name="test",
        source="/opt/ml/processing/output/test"
    )],
    code="scripts/preprocess.py"
)

# Step 2: Training (XGBoost)
xgb_estimator = XGBoost(
    entry_point="scripts/train.py",
    framework_version="1.7-1",
    instance_type="ml.m5.2xlarge",
    instance_count=1,
    role=role,
    hyperparameters={
        "max_depth": 6,
        "eta": 0.2,
        "gamma": 4,
        "min_child_weight": 6,
        "num_round": 200,
        "objective": "binary:logistic",
        "eval_metric": "auc"
    }
)

training_step = TrainingStep(
    name="ModelTraining",
    estimator=xgb_estimator,
    inputs={
        "train": sagemaker.inputs.TrainingInput(
            s3_data=data_prep_step.properties.ProcessingOutputConfig
                .Outputs["train"].S3Output.S3Uri
        ),
        "test": sagemaker.inputs.TrainingInput(
            s3_data=data_prep_step.properties.ProcessingOutputConfig
                .Outputs["test"].S3Output.S3Uri
        )
    }
)

# Step 3: Evaluate — only deploy if AUC > 0.85
eval_step = ProcessingStep(
    name="ModelEvaluation",
    processor=processor,
    inputs=[
        sagemaker.processing.ProcessingInput(
            source=training_step.properties.ModelArtifacts.S3ModelArtifacts,
            destination="/opt/ml/processing/model"
        )
    ],
    code="scripts/evaluate.py"
)

# Conditional deployment gate
auc_condition = ConditionGreaterThanOrEqualTo(
    left=sagemaker.workflow.functions.JsonGet(
        step_name="ModelEvaluation",
        property_file="evaluation.json",
        json_path="metrics.auc.value"
    ),
    right=0.85
)

condition_step = ConditionStep(
    name="CheckAUC",
    conditions=[auc_condition],
    if_steps=[register_step],   # Register model if AUC >= 0.85
    else_steps=[fail_step]      # Fail pipeline if AUC < 0.85
)

pipeline = Pipeline(
    name="recommendation-training-pipeline",
    steps=[data_prep_step, training_step, eval_step, condition_step],
    sagemaker_session=sess
)

pipeline.upsert(role_arn=role)
print("Pipeline registered. Starting execution...")
execution = pipeline.start()
execution.wait()
print("Pipeline complete:", execution.describe()["PipelineExecutionStatus"])
```

```bash
# Run the pipeline
python3 pipeline/training_pipeline.py

# Monitor in console
echo "Pipeline status: https://console.aws.amazon.com/sagemaker/home#/pipelines"
```

---

### Phase 3 — Model Deployment with A/B Testing

#### Step 4: Deploy endpoint with production variants

```bash
# Create endpoint configuration with A/B split
aws sagemaker create-endpoint-config \
  --endpoint-config-name recommendations-ab-test \
  --production-variants '[
    {
      "VariantName": "model-v1",
      "ModelName": "recommendation-model-v1",
      "InstanceType": "ml.c5.xlarge",
      "InitialInstanceCount": 2,
      "InitialVariantWeight": 0.8
    },
    {
      "VariantName": "model-v2",
      "ModelName": "recommendation-model-v2",
      "InstanceType": "ml.c5.xlarge",
      "InitialInstanceCount": 2,
      "InitialVariantWeight": 0.2
    }
  ]' \
  --data-capture-config '{
    "EnableCapture": true,
    "InitialSamplingPercentage": 10,
    "DestinationS3Uri": "s3://ml-monitoring/captured-data/",
    "CaptureOptions": [{"CaptureMode":"Input"},{"CaptureMode":"Output"}]
  }'

# Create endpoint
aws sagemaker create-endpoint \
  --endpoint-name recommendations-prod \
  --endpoint-config-name recommendations-ab-test

aws sagemaker wait endpoint-in-service \
  --endpoint-name recommendations-prod
echo "A/B endpoint live: 80% v1, 20% v2"
```

#### Step 5: Test the endpoint

```bash
# Get recommendations for a user
aws sagemaker-runtime invoke-endpoint \
  --endpoint-name recommendations-prod \
  --content-type application/json \
  --body '{"user_id": "USR-12345", "context": {"page": "home", "device": "mobile"}}' \
  --query 'Body' \
  output.json

cat output.json | python3 -m json.tool
# Expected:
# {
#   "recommendations": ["PROD-001", "PROD-042", "PROD-117"],
#   "scores": [0.92, 0.87, 0.81],
#   "model_variant": "model-v1",
#   "latency_ms": 23
# }
```

---

### Phase 4 — Model Monitor

#### Step 6: Set up drift detection

```bash
# Create Model Monitor schedule
aws sagemaker create-monitoring-schedule \
  --monitoring-schedule-name recommendations-data-quality \
  --monitoring-schedule-config '{
    "ScheduleConfig": {
      "ScheduleExpression": "cron(0 * ? * * *)"
    },
    "MonitoringJobDefinition": {
      "MonitoringInputs": [{
        "EndpointInput": {
          "EndpointName": "recommendations-prod",
          "LocalPath": "/opt/ml/processing/input/endpoint",
          "S3InputMode": "File",
          "S3DataDistributionType": "FullyReplicated"
        }
      }],
      "MonitoringOutputConfig": {
        "MonitoringOutputs": [{
          "S3Output": {
            "S3Uri": "s3://ml-monitoring/reports/",
            "LocalPath": "/opt/ml/processing/output",
            "S3UploadMode": "EndOfJob"
          }
        }]
      },
      "MonitoringResources": {
        "ClusterConfig": {
          "InstanceCount": 1,
          "InstanceType": "ml.m5.xlarge",
          "VolumeSizeInGB": 20
        }
      },
      "MonitoringAppSpecification": {
        "ImageUri": "156813124566.dkr.ecr.us-east-1.amazonaws.com/sagemaker-model-monitor-analyzer"
      },
      "BaselineConfig": {
        "ConstraintsResource": {
          "S3Uri": "s3://ml-monitoring/baseline/constraints.json"
        },
        "StatisticsResource": {
          "S3Uri": "s3://ml-monitoring/baseline/statistics.json"
        }
      }
    }
  }'

echo "Model Monitor running hourly. Alerts on data drift > threshold"
```

#### Step 7: Auto-rollback on metric degradation

```bash
# CloudWatch alarm on model quality metric
aws cloudwatch put-metric-alarm \
  --alarm-name recommendation-auc-degraded \
  --namespace aws/sagemaker/Endpoints/data-metrics \
  --metric-name feature_baseline_drift_auc \
  --dimensions Name=Endpoint,Value=recommendations-prod \
  --period 3600 \
  --evaluation-periods 2 \
  --statistic Average \
  --threshold 0.10 \
  --comparison-operator GreaterThanThreshold \
  --alarm-actions $ROLLBACK_LAMBDA_ARN \
  --alarm-description "AUC drift > 10% — trigger automatic rollback to v1"

echo "Auto-rollback armed: if model quality degrades, reverts to v1 automatically"
```

---

## Validation Checklist

- [ ] Feature Store ingesting features from Glue job
- [ ] Training pipeline succeeding end-to-end
- [ ] Model registered in Model Registry with AUC > 0.85
- [ ] Endpoint serving predictions < 50ms p99
- [ ] A/B traffic split visible in CloudWatch (80/20)
- [ ] Data capture writing samples to S3
- [ ] Model Monitor schedule running hourly
- [ ] Auto-rollback Lambda tested successfully

## Key Lessons Learned

1. **Online vs offline feature store** — Online store (DynamoDB-backed) for sub-10ms feature retrieval at serving time; offline (S3/Glue) for batch training. Never use offline for real-time serving
2. **Model evaluation gate** — Always gate deployment on a quality threshold in the pipeline; prevents accidentally deploying a broken model
3. **Provisioned concurrency for endpoints** — SageMaker endpoints have cold starts too; use Autoscaling with scale-in cooldown of 600s to avoid flapping
4. **A/B test duration** — Run A/B for at least 2 weeks to account for weekly seasonality before declaring a winner
