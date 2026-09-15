terraform {
  required_version = "= 1.12.6"
  backend "s3" {}
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.64.0"
    }
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}

variable "account_id" { type = string }
variable "region" { type = string }
variable "environment_id" { type = string }
variable "hosted_zone_id" { type = string }
variable "base_domain" { type = string }
variable "cluster_public_ip" { type = string }
variable "cluster_security_group_id" { type = string }
variable "authorized_cidr" { type = string }
variable "task_role_name" { type = string }
variable "execution_role_name" { type = string }

locals {
  hostname  = "pg-${var.environment_id}.${var.base_domain}"
  node_port = 30432
  table     = "molejo-${var.environment_id}-application-secrets"
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
}

resource "aws_dynamodb_table" "secrets" {
  name         = local.table
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "reference"
  range_key    = "version"

  attribute {
    name = "reference"
    type = "S"
  }
  attribute {
    name = "version"
    type = "N"
  }
  server_side_encryption { enabled = true }
  tags = local.tags
}

resource "aws_iam_role_policy" "secret_store" {
  name = "molejo-lab-application-secrets"
  role = var.task_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "dynamodb:BatchWriteItem",
        "dynamodb:DeleteItem",
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:TransactWriteItems"
      ]
      Resource = aws_dynamodb_table.secrets.arn
    }]
  })
}

resource "aws_iam_role_policy" "fingerprint_key" {
  name = "molejo-lab-parameter-fingerprint"
  role = var.execution_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "ssm:GetParameters"
      Resource = "arn:aws:ssm:${var.region}:${var.account_id}:parameter/molejo/labs/${var.environment_id}/secrets/parameter-fingerprint-key"
    }]
  })
}

resource "aws_vpc_security_group_ingress_rule" "postgres" {
  security_group_id = var.cluster_security_group_id
  cidr_ipv4         = var.authorized_cidr
  ip_protocol       = "tcp"
  from_port         = local.node_port
  to_port           = local.node_port
  description       = "Authorized PostgreSQL acceptance through Traefik"
  tags              = local.tags
}

resource "aws_route53_record" "postgres" {
  zone_id = var.hosted_zone_id
  name    = local.hostname
  type    = "A"
  ttl     = 60
  records = [var.cluster_public_ip]
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "stateful_application"
  }
}

output "stateful" {
  value = {
    hostname                   = local.hostname
    node_port                  = local.node_port
    authorized_cidr            = var.authorized_cidr
    ingress_rule_id            = aws_vpc_security_group_ingress_rule.postgres.id
    secret_table_name          = aws_dynamodb_table.secrets.name
    secret_table_arn           = aws_dynamodb_table.secrets.arn
    task_role_policy_name      = aws_iam_role_policy.secret_store.name
    execution_role_policy_name = aws_iam_role_policy.fingerprint_key.name
    fingerprint_parameter_name = "/molejo/labs/${var.environment_id}/secrets/parameter-fingerprint-key"
  }
}
