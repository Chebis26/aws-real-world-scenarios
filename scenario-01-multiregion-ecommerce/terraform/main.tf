terraform {
  required_version = ">= 1.7"
  required_providers {
    aws = { source = "hashicorp/aws"; version = "~> 5.0" }
  }
  backend "s3" {
    bucket         = "terraform-state-ecommerce"
    key            = "multiregion/terraform.tfstate"
    region         = "us-east-1"
    encrypt        = true
    dynamodb_table = "terraform-state-lock"
  }
}

variable "region" { type = string }
variable "is_primary" { type = bool; default = true }
variable "environment" { type = string; default = "production" }

provider "aws" { region = var.region }

locals {
  name = "ecommerce-${var.environment}"
  azs  = ["${var.region}a", "${var.region}b", "${var.region}c"]
  tags = { Environment = var.environment; ManagedBy = "Terraform"; Project = "Ecommerce" }
}

module "vpc" {
  source             = "../../../terraform-aws-modules/modules/vpc"
  name               = local.name
  cidr_block         = var.is_primary ? "10.1.0.0/16" : "10.2.0.0/16"
  availability_zones = local.azs
  create_nat_gateway = true
  enable_flow_logs   = true
  tags               = local.tags
}

resource "aws_dynamodb_table" "sessions" {
  name             = "${local.name}-sessions"
  billing_mode     = "PAY_PER_REQUEST"
  hash_key         = "pk"
  range_key        = "sk"
  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES"

  attribute { name = "pk"; type = "S" }
  attribute { name = "sk"; type = "S" }

  ttl { attribute_name = "expires_at"; enabled = true }

  server_side_encryption { enabled = true }
  point_in_time_recovery { enabled = true }

  replica {
    region_name = var.is_primary ? "us-west-2" : "us-east-1"
  }

  tags = local.tags
}

resource "aws_cloudfront_distribution" "this" {
  count = var.is_primary ? 1 : 0

  origin {
    domain_name = aws_lb.this.dns_name
    origin_id   = "alb-${var.region}"

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  enabled             = true
  is_ipv6_enabled     = true
  default_root_object = "index.html"

  default_cache_behavior {
    allowed_methods  = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods   = ["GET", "HEAD"]
    target_origin_id = "alb-${var.region}"

    forwarded_values {
      query_string = true
      headers      = ["Authorization", "Host"]
      cookies { forward = "none" }
    }

    viewer_protocol_policy = "redirect-to-https"
    min_ttl                = 0
    default_ttl            = 3600
    max_ttl                = 86400
    compress               = true
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
    minimum_protocol_version       = "TLSv1.2_2021"
  }

  tags = local.tags
}

resource "aws_lb" "this" {
  name               = "${local.name}-alb"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = module.vpc.public_subnet_ids

  enable_deletion_protection = true
  enable_http2               = true

  access_logs {
    bucket  = aws_s3_bucket.alb_logs.bucket
    enabled = true
  }

  tags = local.tags
}

resource "aws_security_group" "alb" {
  name        = "${local.name}-alb-sg"
  vpc_id      = module.vpc.vpc_id
  description = "ALB security group"

  ingress { from_port = 443; to_port = 443; protocol = "tcp"; cidr_blocks = ["0.0.0.0/0"] }
  ingress { from_port = 80; to_port = 80; protocol = "tcp"; cidr_blocks = ["0.0.0.0/0"] }
  egress { from_port = 0; to_port = 0; protocol = "-1"; cidr_blocks = ["0.0.0.0/0"] }

  tags = local.tags
}

resource "aws_s3_bucket" "alb_logs" {
  bucket        = "${local.name}-alb-logs-${data.aws_caller_identity.current.account_id}"
  force_destroy = false
  tags          = local.tags
}

data "aws_caller_identity" "current" {}

output "alb_dns_name" { value = aws_lb.this.dns_name }
output "vpc_id" { value = module.vpc.vpc_id }
output "private_subnet_ids" { value = module.vpc.private_subnet_ids }
