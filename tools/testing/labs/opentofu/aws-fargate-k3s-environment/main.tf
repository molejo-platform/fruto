terraform {
  required_version = "= 1.12.6"
  backend "s3" {}
}

variable "environment_id" {
  type = string
}

variable "account_id" {
  type = string
}

variable "region" {
  type = string
}

variable "state_key" {
  type = string
}

variable "lock_table" {
  type = string
}

output "environment_identity" {
  value = {
    composition      = "aws-fargate-k3s"
    environment_id   = var.environment_id
    account_id       = var.account_id
    region           = var.region
    state_key        = var.state_key
    lock_table       = var.lock_table
    lock_mode        = "dynamodb"
    opentofu_version = "1.12.6"
  }
}
