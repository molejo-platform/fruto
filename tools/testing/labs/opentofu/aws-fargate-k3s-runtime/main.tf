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
variable "vpc_id" { type = string }
variable "https_listener_arn" { type = string }
variable "control_plane_hostname" { type = string }
variable "alb_security_group_id" { type = string }
variable "task_security_group_id" { type = string }
variable "cluster_security_group_id" { type = string }
variable "execution_role_name" { type = string }
variable "node_role_name" { type = string }
variable "records_bucket" { type = string }
variable "artifact_keys" { type = list(string) }

locals {
  namespace_name = "molejo-${var.environment_id}.internal"
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
}

resource "aws_service_discovery_private_dns_namespace" "runtime" {
  name = local.namespace_name
  vpc  = var.vpc_id
  tags = local.tags
}

resource "aws_service_discovery_service" "control_plane" {
  name = "control-plane"
  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.runtime.id
    dns_records {
      ttl  = 10
      type = "A"
    }
    routing_policy = "MULTIVALUE"
  }
  tags = local.tags
}

resource "aws_lb_target_group" "agent_enrollment" {
  name                 = "molejo-${var.environment_id}-enroll"
  port                 = 8081
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 10

  health_check {
    enabled             = true
    path                = "/healthz"
    protocol            = "HTTP"
    healthy_threshold   = 2
    unhealthy_threshold = 2
    timeout             = 5
    interval            = 30
    matcher             = "200-499"
  }

  tags = local.tags
}

resource "aws_lb_listener_rule" "agent_enrollment" {
  listener_arn = var.https_listener_arn
  priority     = 100

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.agent_enrollment.arn
  }

  condition {
    path_pattern {
      values = ["/agent/*"]
    }
  }

  condition {
    host_header {
      values = [var.control_plane_hostname]
    }
  }

  tags = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "agent_grpc" {
  security_group_id            = var.task_security_group_id
  referenced_security_group_id = var.cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 8443
  to_port                      = 8443
  description                  = "Cluster Agent mTLS to Control Plane"
  tags                         = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "agent_enrollment" {
  security_group_id            = var.task_security_group_id
  referenced_security_group_id = var.alb_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 8081
  to_port                      = 8081
  description                  = "ALB HTTPS enrollment to Control Plane"
  tags                         = local.tags
}

resource "aws_vpc_security_group_egress_rule" "agent_enrollment" {
  security_group_id            = var.alb_security_group_id
  referenced_security_group_id = var.task_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 8081
  to_port                      = 8081
  description                  = "ALB HTTPS enrollment to Control Plane"
  tags                         = local.tags
}

resource "aws_iam_role_policy" "control_plane_tls" {
  name = "molejo-lab-agent-tls"
  role = var.execution_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "ssm:GetParameters"
      Resource = "arn:aws:ssm:${var.region}:${var.account_id}:parameter/molejo/labs/${var.environment_id}/secrets/agent-*"
    }]
  })
}

resource "aws_iam_role_policy" "node_runtime" {
  name = "molejo-lab-runtime"
  role = var.node_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${var.region}:${var.account_id}:parameter/molejo/labs/${var.environment_id}/secrets/agent-enrollment-token"
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = [for key in var.artifact_keys : "arn:aws:s3:::${var.records_bucket}/${key}"]
      },
    ]
  })
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "runtime"
  }
}

output "runtime" {
  value = {
    namespace_id                      = aws_service_discovery_private_dns_namespace.runtime.id
    service_id                        = aws_service_discovery_service.control_plane.id
    service_arn                       = aws_service_discovery_service.control_plane.arn
    agent_grpc_hostname               = "control-plane.${local.namespace_name}"
    agent_enrollment_target_group_arn = aws_lb_target_group.agent_enrollment.arn
  }
}
