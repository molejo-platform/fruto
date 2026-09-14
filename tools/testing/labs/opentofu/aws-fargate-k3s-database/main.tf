terraform {
  required_version = "= 1.12.6"
  backend "s3" {}
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.64.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "= 3.7.2"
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
variable "postgres_version" { type = string }
variable "instance_class" { type = string }
variable "storage_gib" { type = number }
variable "ca_bundle_uri" { type = string }
variable "ca_bundle_sha256" { type = string }
variable "records_bucket" { type = string }
variable "ca_bundle_key" { type = string }
variable "registry_repository_arns" { type = list(string) }

locals {
  name = "molejo-${var.environment_id}"
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
  secret_name = "/molejo/labs/${var.environment_id}/secrets/database-url"
  database_url = format(
    "postgres://molejo:%s@%s:%d/molejo?sslmode=verify-full",
    urlencode(random_password.database.result),
    aws_db_instance.database.address,
    aws_db_instance.database.port,
  )
  output_document = {
    schema_version = 1
    composition    = "aws-fargate-k3s"
    component      = "database"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    data = {
      database_url_ref = {
        type    = "ssm_secure_string"
        name    = local.secret_name
        version = aws_ssm_parameter.database_url.version
      }
      ca_bundle_ref = {
        uri    = var.ca_bundle_uri
        sha256 = var.ca_bundle_sha256
      }
    }
  }
}

resource "random_password" "database" {
  length           = 32
  special          = true
  override_special = "-._~"
}

resource "aws_db_subnet_group" "database" {
  name       = local.name
  subnet_ids = var.subnet_ids
  tags       = local.tags
}

resource "aws_security_group" "database" {
  name_prefix = "${local.name}-db-"
  description = "Private PostgreSQL for Molejo lab ${var.environment_id}"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_security_group" "probe" {
  name_prefix = "${local.name}-probe-"
  description = "Temporary SSM database probe for Molejo lab ${var.environment_id}"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "probe_to_database" {
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = aws_security_group.probe.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "PostgreSQL from the temporary SSM probe"
}

resource "aws_vpc_security_group_egress_rule" "probe_https" {
  security_group_id = aws_security_group.probe.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
  description       = "SSM, ECR and package downloads over HTTPS"
}

resource "aws_vpc_security_group_egress_rule" "probe_database" {
  security_group_id            = aws_security_group.probe.id
  referenced_security_group_id = aws_security_group.database.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "PostgreSQL probe"
}

resource "aws_db_instance" "database" {
  identifier                          = local.name
  engine                              = "postgres"
  engine_version                      = var.postgres_version
  instance_class                      = var.instance_class
  allocated_storage                   = var.storage_gib
  storage_type                        = "gp3"
  storage_encrypted                   = true
  db_name                             = "molejo"
  username                            = "molejo"
  password                            = random_password.database.result
  port                                = 5432
  db_subnet_group_name                = aws_db_subnet_group.database.name
  vpc_security_group_ids              = [aws_security_group.database.id]
  publicly_accessible                 = false
  multi_az                            = false
  backup_retention_period             = 0
  delete_automated_backups            = true
  skip_final_snapshot                 = true
  deletion_protection                 = false
  auto_minor_version_upgrade          = false
  apply_immediately                   = true
  performance_insights_enabled        = false
  monitoring_interval                 = 0
  iam_database_authentication_enabled = false
  copy_tags_to_snapshot               = false
  tags                                = local.tags
}

resource "aws_ssm_parameter" "database_url" {
  name        = local.secret_name
  description = "Molejo lab database URL"
  type        = "SecureString"
  value       = local.database_url
  tags        = local.tags
}

resource "aws_iam_role" "probe" {
  name = "molejo-lab-${var.environment_id}-db-probe"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "ec2.amazonaws.com"
      }
      Action = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "probe_ssm" {
  role       = aws_iam_role.probe.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "probe" {
  name = "molejo-lab-database-probe"
  role = aws_iam_role.probe.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = aws_ssm_parameter.database_url.arn
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "arn:aws:s3:::${var.records_bucket}/${var.ca_bundle_key}"
      },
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
    ]
  })
}

resource "aws_iam_instance_profile" "probe" {
  name = "molejo-lab-${var.environment_id}-db-probe"
  role = aws_iam_role.probe.name
  tags = local.tags
}

resource "aws_ssm_parameter" "output" {
  name        = "/molejo/labs/${var.environment_id}/outputs/database"
  description = "Molejo lab database output"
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
    stage          = "database"
  }
}

output "contract" { value = local.output_document }
output "database" {
  value = {
    identifier                 = aws_db_instance.database.identifier
    address                    = aws_db_instance.database.address
    port                       = aws_db_instance.database.port
    database_name              = aws_db_instance.database.db_name
    database_security_group_id = aws_security_group.database.id
    probe_security_group_id    = aws_security_group.probe.id
    probe_instance_profile     = aws_iam_instance_profile.probe.name
    secret_name                = aws_ssm_parameter.database_url.name
    secret_version             = aws_ssm_parameter.database_url.version
  }
}
