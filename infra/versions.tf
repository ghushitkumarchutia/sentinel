terraform {
  required_version = "= 1.17.2"

  backend "local" {}

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.74.0"
    }
  }
}

locals {
  project_tags = {
    Project   = "sentinel"
    ManagedBy = "Terraform"
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]

  default_tags {
    tags = local.project_tags
  }
}
