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
variable "subnet_ids" { type = list(string) }
variable "hosted_zone_id" { type = string }
variable "base_domain" { type = string }
variable "certificate_arn" { type = string }
variable "log_retention_days" { type = number }
variable "registry_repository_arns" { type = list(string) }
variable "database_security_group_id" { type = string }
variable "database_secret_name" { type = string }

locals {
  name           = "molejo-${var.environment_id}"
  hostname       = "cp-${var.environment_id}.${var.base_domain}"
  container_port = 8080
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
  output_document = {
    schema_version = 1
    composition    = "aws-fargate-k3s"
    component      = "control_plane_host"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    data = {
      cluster_arn            = aws_ecs_cluster.control_plane.arn
      execution_role_arn     = aws_iam_role.execution.arn
      task_role_arn          = aws_iam_role.task.arn
      log_group              = aws_cloudwatch_log_group.control_plane.name
      alb_arn                = aws_lb.control_plane.arn
      alb_dns_name           = aws_lb.control_plane.dns_name
      listener_arn           = aws_lb_listener.https.arn
      target_group_arn       = aws_lb_target_group.control_plane.arn
      task_security_group_id = aws_security_group.task.id
      hostname               = local.hostname
      container_port         = local.container_port
    }
  }
}

resource "aws_ecs_cluster" "control_plane" {
  name = "${local.name}-control-plane"

  setting {
    name  = "containerInsights"
    value = "disabled"
  }

  tags = local.tags
}

resource "aws_cloudwatch_log_group" "control_plane" {
  name              = "/molejo/labs/${var.environment_id}/control-plane"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_iam_role" "execution" {
  name = "${local.name}-task-execution"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "ecs-tasks.amazonaws.com"
      }
      Action = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "execution" {
  name = "molejo-lab-execution"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = var.registry_repository_arns
      },
      {
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ]
        Resource = "${aws_cloudwatch_log_group.control_plane.arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameters"
        Resource = "arn:aws:ssm:${var.region}:${var.account_id}:parameter${var.database_secret_name}"
      },
    ]
  })
}

resource "aws_iam_role" "task" {
  name = "${local.name}-task"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "ecs-tasks.amazonaws.com"
      }
      Action = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_security_group" "alb" {
  name_prefix = "${local.name}-alb-"
  description = "Public HTTPS entry for Molejo lab ${var.environment_id}"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_security_group" "task" {
  name_prefix = "${local.name}-task-"
  description = "Future Molejo control plane tasks for ${var.environment_id}"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "alb_https" {
  security_group_id = aws_security_group.alb.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
  description       = "Public HTTPS"
}

resource "aws_vpc_security_group_egress_rule" "alb_to_task" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.task.id
  ip_protocol                  = "tcp"
  from_port                    = local.container_port
  to_port                      = local.container_port
  description                  = "ALB to future control plane tasks"
}

resource "aws_vpc_security_group_ingress_rule" "alb_to_task" {
  security_group_id            = aws_security_group.task.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = local.container_port
  to_port                      = local.container_port
  description                  = "Application traffic from ALB"
}

resource "aws_vpc_security_group_egress_rule" "task_https" {
  security_group_id = aws_security_group.task.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
  description       = "ECR, logs and AWS APIs over HTTPS"
}

resource "aws_vpc_security_group_egress_rule" "task_database" {
  security_group_id            = aws_security_group.task.id
  referenced_security_group_id = var.database_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "Control plane PostgreSQL connection"
}

resource "aws_vpc_security_group_ingress_rule" "task_to_database" {
  security_group_id            = var.database_security_group_id
  referenced_security_group_id = aws_security_group.task.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "PostgreSQL from future control plane tasks"
}

resource "aws_lb" "control_plane" {
  name                       = "${local.name}-cp"
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.subnet_ids
  enable_deletion_protection = false
  drop_invalid_header_fields = true
  preserve_host_header       = true
  idle_timeout               = 60
  tags                       = local.tags
}

resource "aws_lb_target_group" "control_plane" {
  name                 = "${local.name}-cp"
  port                 = local.container_port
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
    matcher             = "200-399"
  }

  tags = local.tags
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.control_plane.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.control_plane.arn
  }

  tags = local.tags
}

resource "aws_route53_record" "control_plane" {
  zone_id = var.hosted_zone_id
  name    = local.hostname
  type    = "A"

  alias {
    name                   = aws_lb.control_plane.dns_name
    zone_id                = aws_lb.control_plane.zone_id
    evaluate_target_health = false
  }
}

resource "aws_ssm_parameter" "output" {
  name        = "/molejo/labs/${var.environment_id}/outputs/control-plane-host"
  description = "Molejo lab control plane host output"
  type        = "String"
  value       = jsonencode(local.output_document)
  tags        = local.tags
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "control_plane_host"
  }
}

output "contract" { value = local.output_document }
output "teardown" {
  value = {
    alb_security_group_id = aws_security_group.alb.id
  }
}
