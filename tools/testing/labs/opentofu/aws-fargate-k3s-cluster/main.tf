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
variable "subnet_id" { type = string }
variable "ami_id" { type = string }
variable "instance_type" { type = string }
variable "root_disk_gib" { type = number }
variable "registry_pull_policy_arn" { type = string }
variable "records_bucket" { type = string }
variable "credential_provider_key" { type = string }

locals {
  name = "molejo-${var.environment_id}-k3s"
  tags = {
    ManagedBy     = "molejo-test-tools"
    Composition   = "aws-fargate-k3s"
    EnvironmentId = var.environment_id
  }
}

resource "aws_iam_role" "node" {
  name = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "ecr" {
  role       = aws_iam_role.node.name
  policy_arn = var.registry_pull_policy_arn
}

resource "aws_iam_role_policy" "artifact" {
  name = "molejo-lab-cluster-artifact"
  role = aws_iam_role.node.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "s3:GetObject"
      Resource = "arn:aws:s3:::${var.records_bucket}/tests/molejo/environments/${var.environment_id}/artifacts/k3s/*"
    }]
  })
}

resource "aws_iam_instance_profile" "node" {
  name = local.name
  role = aws_iam_role.node.name
  tags = local.tags
}

resource "aws_security_group" "node" {
  name_prefix = "${local.name}-"
  description = "Molejo K3s lab node without inbound access"
  vpc_id      = var.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_egress_rule" "node" {
  security_group_id = aws_security_group.node.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
  description       = "K3s bootstrap and AWS APIs"
}

resource "aws_instance" "node" {
  ami                         = var.ami_id
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  vpc_security_group_ids      = [aws_security_group.node.id]
  associate_public_ip_address = true
  iam_instance_profile        = aws_iam_instance_profile.node.name

  credit_specification { cpu_credits = "standard" }

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_disk_gib
    encrypted             = true
    delete_on_termination = true
    tags                  = local.tags
  }

  tags = merge(local.tags, { Name = local.name })
}

output "identity" {
  value = {
    composition    = "aws-fargate-k3s"
    environment_id = var.environment_id
    account_id     = var.account_id
    region         = var.region
    stage          = "cluster"
  }
}

output "cluster" {
  value = {
    instance_id           = aws_instance.node.id
    private_ip            = aws_instance.node.private_ip
    security_group_id     = aws_security_group.node.id
    role_name             = aws_iam_role.node.name
    instance_profile_name = aws_iam_instance_profile.node.name
    root_volume_id        = aws_instance.node.root_block_device[0].volume_id
  }
}
