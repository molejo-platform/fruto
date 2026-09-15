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
variable "cluster_instance_id" { type = string }
variable "cluster_security_group_id" { type = string }
variable "node_role_name" { type = string }

locals {
  name           = "molejo-${var.environment_id}-edge"
  exact_hostname = "testkit-${var.environment_id}.${var.base_domain}"
  pool_hostname  = "pool-${var.environment_id}.${var.base_domain}"
  node_port      = 32443
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
}

resource "aws_ecr_repository" "testkit" {
  name                 = "molejo-lab/${var.environment_id}/testkit"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true
  encryption_configuration { encryption_type = "AES256" }
  image_scanning_configuration { scan_on_push = true }
  tags = local.tags
}

resource "aws_iam_role_policy" "testkit_pull" {
  name = "molejo-lab-testkit-pull"
  role = var.node_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.testkit.arn
      },
    ]
  })
}

resource "aws_security_group" "alb" {
  name_prefix = "${local.name}-"
  description = "Temporary public HTTPS edge for Molejo Testkit"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "https" {
  security_group_id = aws_security_group.alb.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
  description       = "Public HTTPS"
}

resource "aws_vpc_security_group_egress_rule" "to_k3s" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = var.cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = local.node_port
  to_port                      = local.node_port
  description                  = "ALB to Traefik NodePort"
}

resource "aws_vpc_security_group_ingress_rule" "from_alb" {
  security_group_id            = var.cluster_security_group_id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = local.node_port
  to_port                      = local.node_port
  description                  = "Traefik NodePort from environment ALB"
  tags                         = local.tags
}

resource "aws_lb" "edge" {
  name                       = "molejo-${var.environment_id}-edge"
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.subnet_ids
  enable_deletion_protection = false
  drop_invalid_header_fields = true
  preserve_host_header       = true
  tags                       = local.tags
}

resource "aws_lb_target_group" "edge" {
  name        = "molejo-${var.environment_id}-edge"
  port        = local.node_port
  protocol    = "HTTPS"
  target_type = "instance"
  vpc_id      = var.vpc_id

  health_check {
    enabled             = true
    path                = "/"
    protocol            = "HTTPS"
    healthy_threshold   = 2
    unhealthy_threshold = 2
    timeout             = 5
    interval            = 15
    matcher             = "200-499"
  }
  tags = local.tags
}

resource "aws_lb_target_group_attachment" "edge" {
  target_group_arn = aws_lb_target_group.edge.arn
  target_id        = var.cluster_instance_id
  port             = local.node_port
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.edge.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.edge.arn
  }
  tags = local.tags
}

resource "aws_route53_record" "exact" {
  zone_id = var.hosted_zone_id
  name    = local.exact_hostname
  type    = "A"
  alias {
    name                   = aws_lb.edge.dns_name
    zone_id                = aws_lb.edge.zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "pool" {
  zone_id = var.hosted_zone_id
  name    = local.pool_hostname
  type    = "A"
  alias {
    name                   = aws_lb.edge.dns_name
    zone_id                = aws_lb.edge.zone_id
    evaluate_target_health = false
  }
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "stateless_application"
  }
}

output "edge" {
  value = {
    load_balancer_arn  = aws_lb.edge.arn
    load_balancer_dns  = aws_lb.edge.dns_name
    target_group_arn   = aws_lb_target_group.edge.arn
    exact_hostname     = local.exact_hostname
    pool_hostname      = local.pool_hostname
    node_port          = local.node_port
    testkit_repository = aws_ecr_repository.testkit.repository_url
    alb_security_group = aws_security_group.alb.id
  }
}
