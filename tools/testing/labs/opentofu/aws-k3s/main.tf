terraform {
  required_version = ">= 1.9, < 2.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
provider "aws" {
  region              = var.region
  profile             = var.profile
  allowed_account_ids = [var.account_id]
}
variable "region" { type = string }
variable "profile" { type = string }
variable "account_id" { type = string }
variable "vpc_id" { type = string }
variable "subnet_id" { type = string }
variable "ami_id" { type = string }
variable "instance_profile" { type = string }
variable "instance_type" { type = string }
variable "disk_gib" { type = number }
variable "run_id" { type = string }
locals {
  tags = { ManagedBy = "molejo-k3s-lab", LabRun = var.run_id }
}
resource "aws_security_group" "node" {
  name_prefix = "${var.run_id}-"
  description = "Disposable K3s: no inbound; administration through SSM"
  vpc_id      = var.vpc_id
  # Shared subnet routes and NACLs are observed, never owned by this stack.
  egress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = local.tags
}
resource "aws_instance" "node" {
  ami                         = var.ami_id
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  vpc_security_group_ids      = [aws_security_group.node.id]
  associate_public_ip_address = true
  iam_instance_profile        = var.instance_profile
  credit_specification { cpu_credits = "standard" }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }
  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.disk_gib
    encrypted             = true
    delete_on_termination = true
    tags                  = local.tags
  }
  tags = merge(local.tags, { Name = var.run_id })
}
output "instance_id" { value = aws_instance.node.id }
output "private_ip" { value = aws_instance.node.private_ip }
output "sg_id" { value = aws_security_group.node.id }

variable "registry_sg_id" { type = string }
resource "aws_vpc_security_group_ingress_rule" "registry_pull" {
  security_group_id            = var.registry_sg_id
  referenced_security_group_id = aws_security_group.node.id
  ip_protocol                  = "tcp"
  from_port                    = 5000
  to_port                      = 5000
  description                  = "Owned K3s lab access to its registry"
  tags                         = local.tags
}
