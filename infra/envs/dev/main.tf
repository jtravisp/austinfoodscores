# The dev environment. Locally:  $env:AWS_PROFILE = "afs-dev"  (PowerShell)
#                                export AWS_PROFILE=afs-dev     (bash)
# then: terraform -chdir=infra/envs/dev init / plan / apply
# In CI, credentials come from the GitHub OIDC roles instead of a profile,
# which is why no `profile` is set here.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    bucket       = "afs-tfstate-060516714585"
    key          = "env/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
  }
}

provider "aws" {
  region              = "us-east-1"
  allowed_account_ids = ["060516714585"]

  default_tags {
    tags = {
      Project   = "afs"
      Env       = "dev"
      ManagedBy = "terraform"
    }
  }
}

locals {
  name = "afs-dev"
  # Built by `uv run python scripts/build_lambda.py` before plan/apply.
  lambda_zip = "${path.root}/../../../build/lambda.zip"
}

module "network" {
  source = "../../modules/network"

  name              = local.name
  cidr              = "10.20.0.0/16"
  flow_logs_enabled = false
}

# Dev is disposable: no backups, no final snapshot, no deletion protection.
# `terraform destroy` between sessions; rebuild with apply + remote-migrate + remote-ingest.
module "database" {
  source = "../../modules/database"

  name                     = local.name
  subnet_ids               = module.network.private_subnet_ids
  rds_security_group_id    = module.network.rds_security_group_id
  lambda_security_group_id = module.network.lambda_security_group_id
  lambda_zip               = local.lambda_zip

  backup_retention_days = 0
  deletion_protection   = false
  skip_final_snapshot   = true
  apply_immediately     = true
}

# Dev: 90-day slice, no schedules (run with `uv run afs remote-ingest --env dev`).
module "ingest" {
  source = "../../modules/ingest"

  name                     = local.name
  lambda_zip               = local.lambda_zip
  subnet_ids               = module.network.private_subnet_ids
  lambda_security_group_id = module.network.lambda_security_group_id
  connection_env           = module.database.connection_env
  dbuser_arn_prefix        = module.database.dbuser_arn_prefix
  db_identifier            = module.database.identifier
  db_arn                   = module.database.arn
  migrate_function_arn     = module.database.migrate_function_arn
  data_bucket              = module.frontend.data_bucket
  data_bucket_arn          = module.frontend.data_bucket_arn
  distribution_id          = module.frontend.distribution_id
  distribution_arn         = module.frontend.distribution_arn

  since_days       = 90
  force_destroy    = true
  schedule_enabled = false
}

# Dev: no custom domain; the site is served from its *.cloudfront.net name.
module "frontend" {
  source = "../../modules/frontend"

  name          = local.name
  force_destroy = true
}

output "site_url" {
  value = module.frontend.url
}

output "site_bucket" {
  value = module.frontend.site_bucket
}

output "distribution_id" {
  value = module.frontend.distribution_id
}

output "data_bucket" {
  value = module.frontend.data_bucket
}

output "state_machine_arn" {
  value = module.ingest.state_machine_arn
}

output "raw_bucket" {
  value = module.ingest.raw_bucket
}

output "db_address" {
  value = module.database.address
}

output "migrate_function_name" {
  value = module.database.migrate_function_name
}
