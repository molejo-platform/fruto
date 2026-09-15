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
variable "subnet_ids" { type = list(string) }
variable "vpc_cidr" { type = string }
variable "cluster_arn" { type = string }
variable "execution_role_arn" { type = string }
variable "task_role_arn" { type = string }
variable "log_group" { type = string }
variable "target_group_arn" { type = string }
variable "task_security_group_id" { type = string }
variable "database_secret_name" { type = string }
variable "database_ca_pem" {
  type      = string
  sensitive = true
}
variable "control_plane_image" { type = string }
variable "console_image" { type = string }
variable "hostname" { type = string }
variable "architecture" { type = string }
variable "cpu" { type = number }
variable "memory_mib" { type = number }
variable "replicas" { type = number }
variable "owner_hash_parameter_name" { type = string }

locals {
  name          = "molejo-${var.environment_id}"
  registry_host = "${var.account_id}.dkr.ecr.${var.region}.amazonaws.com"
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
  control_plane_environment = [
    { name = "MOLEJO_MODE", value = "production" },
    { name = "MOLEJO_HTTP_ADDR", value = "127.0.0.1:8081" },
    { name = "MOLEJO_PUBLIC_URL", value = "https://${var.hostname}" },
    { name = "MOLEJO_ALLOWED_ORIGIN", value = "https://${var.hostname}" },
    { name = "MOLEJO_ALLOWED_HOSTS", value = var.hostname },
    { name = "MOLEJO_ALLOWED_REGISTRIES", value = local.registry_host },
    { name = "MOLEJO_TRUSTED_PROXY_CIDRS", value = var.vpc_cidr },
    { name = "MOLEJO_COOKIE_SECURE", value = "true" },
    { name = "MOLEJO_DATABASE_CA_PEM", value = var.database_ca_pem },
  ]
  control_plane_container = {
    name      = "control-plane-api"
    image     = var.control_plane_image
    essential = true
    command   = ["serve"]
    portMappings = [
      { name = "api-http", containerPort = 8081, hostPort = 8081, protocol = "tcp" },
      { name = "agent-grpc", containerPort = 8443, hostPort = 8443, protocol = "tcp" },
    ]
    environment = local.control_plane_environment
    secrets = [{
      name      = "MOLEJO_DATABASE_URL"
      valueFrom = "arn:aws:ssm:${var.region}:${var.account_id}:parameter${var.database_secret_name}"
    }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = var.log_group
        awslogs-region        = var.region
        awslogs-stream-prefix = "service"
      }
    }
  }
}

resource "aws_ecs_task_definition" "control_plane" {
  family                   = "${local.name}-control-plane"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory_mib
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn
  container_definitions = jsonencode([
    local.control_plane_container,
    {
      name      = "console-web"
      image     = var.console_image
      essential = true
      portMappings = [{
        name          = "console-http"
        containerPort = 8080
        hostPort      = 8080
        protocol      = "tcp"
      }]
      environment = [{ name = "MOLEJO_CONSOLE_API_MODE", value = "local-http" }]
      healthCheck = {
        command     = ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1:8080/readyz || exit 1"]
        interval    = 10
        timeout     = 5
        retries     = 3
        startPeriod = 10
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = var.log_group
          awslogs-region        = var.region
          awslogs-stream-prefix = "console"
        }
      }
    },
  ])

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.architecture == "arm64" ? "ARM64" : "X86_64"
  }

  tags = local.tags
}

resource "aws_iam_role_policy" "bootstrap_secret" {
  name = "molejo-lab-bootstrap"
  role = element(reverse(split("/", var.execution_role_arn)), 0)
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "ssm:GetParameters"
      Resource = "arn:aws:ssm:${var.region}:${var.account_id}:parameter${var.owner_hash_parameter_name}"
    }]
  })
}

resource "aws_ecs_service" "control_plane" {
  name                               = "control-plane"
  cluster                            = var.cluster_arn
  task_definition                    = aws_ecs_task_definition.control_plane.arn
  desired_count                      = 0
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 60
  enable_ecs_managed_tags            = true
  propagate_tags                     = "SERVICE"

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [var.task_security_group_id]
    assign_public_ip = true
  }

  load_balancer {
    target_group_arn = var.target_group_arn
    container_name   = "console-web"
    container_port   = 8080
  }

  lifecycle {
    ignore_changes = [desired_count, task_definition]
  }

  tags = local.tags
}

resource "aws_ssm_parameter" "output" {
  name        = "/molejo/labs/${var.environment_id}/outputs/control-plane"
  description = "Molejo lab control plane output"
  type        = "String"
  value = jsonencode({
    cluster_arn         = var.cluster_arn
    service_name        = aws_ecs_service.control_plane.name
    task_definition_arn = aws_ecs_task_definition.control_plane.arn
    hostname            = var.hostname
    workspace_id        = "ws-${var.environment_id}aaaaaaaaaaaaaaa"
    owner_password_ref  = "/molejo/labs/${var.environment_id}/secrets/owner-password"
    owner_hash_ref      = var.owner_hash_parameter_name
  })
  tags = local.tags
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "control_plane"
  }
}

output "control_plane" {
  value = {
    cluster_arn         = var.cluster_arn
    service_name        = aws_ecs_service.control_plane.name
    task_definition_arn = aws_ecs_task_definition.control_plane.arn
    hostname            = var.hostname
    workspace_id        = "ws-${var.environment_id}aaaaaaaaaaaaaaa"
    owner_password_ref  = "/molejo/labs/${var.environment_id}/secrets/owner-password"
    owner_hash_ref      = var.owner_hash_parameter_name
  }
}
