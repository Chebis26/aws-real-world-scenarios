# AWS Real-World Scenarios — 10 Large-Scale Projects

[![AWS](https://img.shields.io/badge/AWS-Production_Scenarios-FF9900?logo=amazon-aws)](https://aws.amazon.com/)
[![Terraform](https://img.shields.io/badge/IaC-Terraform-623CE4?logo=terraform)](https://www.terraform.io/)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Ten production-scale AWS scenarios with full architecture diagrams, step-by-step execution guides, Terraform infrastructure-as-code, and automation scripts. Each scenario mirrors real enterprise challenges at scale.

---

## Scenario Index

| # | Scenario | AWS Services | Complexity |
|---|----------|-------------|-----------|
| [01](scenario-01-multiregion-ecommerce/) | Multi-Region Active-Active E-Commerce | Route 53, CloudFront, EKS, Aurora Global, DynamoDB Global | ⭐⭐⭐⭐⭐ |
| [02](scenario-02-realtime-data-pipeline/) | Real-Time Data Pipeline (10M events/day) | Kinesis, Lambda, Glue, S3, Athena, QuickSight | ⭐⭐⭐⭐ |
| [03](scenario-03-eks-platform/) | Enterprise Kubernetes Platform on EKS | EKS, Karpenter, ArgoCD, Istio, Prometheus, Grafana | ⭐⭐⭐⭐⭐ |
| [04](scenario-04-serverless-microservices/) | Serverless Microservices API at Scale | API Gateway, Lambda, DynamoDB, SQS, EventBridge | ⭐⭐⭐⭐ |
| [05](scenario-05-disaster-recovery/) | Multi-Region Disaster Recovery (RTO < 1hr) | Route 53, RDS, S3, Lambda, Step Functions | ⭐⭐⭐⭐ |
| [06](scenario-06-ml-platform/) | Production ML Platform | SageMaker, S3, ECR, Step Functions, Feature Store | ⭐⭐⭐⭐⭐ |
| [07](scenario-07-zero-downtime-migration/) | Zero-Downtime Database Migration | DMS, RDS, Aurora, Route 53, Blue/Green | ⭐⭐⭐⭐ |
| [08](scenario-08-cost-optimization/) | FinOps — $500K/year Cloud Cost Reduction | Cost Explorer, Compute Optimizer, Savings Plans | ⭐⭐⭐ |
| [09](scenario-09-compliance-automation/) | Automated Compliance (SOC 2 / PCI DSS) | Config, Security Hub, Lambda, Systems Manager | ⭐⭐⭐⭐ |
| [10](scenario-10-hybrid-cloud/) | Hybrid Cloud — On-Premises to AWS | Direct Connect, Transit Gateway, VPN, AD Connector | ⭐⭐⭐⭐⭐ |

---

## How Each Scenario is Structured

```
scenario-XX-name/
├── README.md              ← Full scenario guide with architecture diagrams
├── docs/
│   ├── architecture.md    ← Detailed architecture breakdown
│   └── runbook.md         ← Operational runbook
├── terraform/             ← Production Terraform (init → plan → apply)
├── scripts/               ← Python/Bash automation scripts
└── k8s/                   ← Kubernetes manifests (where applicable)
```

Each README includes:
- **Business Problem** — why this scenario matters
- **Architecture Diagram** — ASCII + description
- **Step-by-Step Execution** — exact commands to run
- **Validation Steps** — how to verify it works
- **Estimated Cost** — monthly AWS spend
- **Lessons Learned** — real-world gotchas

---

## Prerequisites

```bash
# Required tools
aws --version          # AWS CLI v2
terraform --version    # >= 1.7
kubectl version        # >= 1.29 (scenarios 03, 04)
helm version           # >= 3.x  (scenario 03)
python3 --version      # >= 3.12
docker --version       # >= 24.x (scenarios 03, 06)
```

## License

MIT License
