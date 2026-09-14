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

locals {
  roles = toset([
    "platform_operator",
    "cluster_agent",
    "control_plane_api",
    "console_web",
  ])
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
  repositories = {
    for role, repository in aws_ecr_repository.component : role => {
      name = repository.name
      uri  = repository.repository_url
      arn  = repository.arn
    }
  }
  output_document = {
    schema_version = 1
    composition    = "aws-fargate-k3s"
    component      = "registry"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    data = {
      repositories = local.repositories
    }
  }
}

resource "aws_ecr_repository" "component" {
  for_each             = local.roles
  name                 = "molejo-lab/${var.environment_id}/${replace(each.key, "_", "-")}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  encryption_configuration {
    encryption_type = "AES256"
  }

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = local.tags
}

resource "aws_iam_policy" "pull" {
  name        = "molejo-lab-${var.environment_id}-ecr-pull"
  description = "Pull only the ECR repositories owned by this Molejo lab environment"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "Authorization"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid    = "PullEnvironmentImages"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = values(aws_ecr_repository.component)[*].arn
      },
    ]
  })
  tags = local.tags
}

resource "aws_ssm_parameter" "output" {
  name        = "/molejo/labs/${var.environment_id}/outputs/registry"
  description = "Molejo lab registry output"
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
    stage          = "registry"
  }
}

output "contract" { value = local.output_document }
output "pull_policy_arn" { value = aws_iam_policy.pull.arn }
