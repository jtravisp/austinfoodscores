# The prod environment: https://austinfood.travispollard.com
#
# Same modules as dev; the differences are all here and all deliberate:
# full dataset, weekly ingest + daily DB sleep schedules, protected database,
# flow logs, custom domain, alarms. Applied by CI from the protected `production` GitHub environment.
# Locally:  $env:AWS_PROFILE = "afs-prod"; terraform -chdir=infra/envs/prod plan

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    bucket       = "afs-tfstate-169406897968"
    key          = "env/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
  }
}

provider "aws" {
  region              = "us-east-1"
  allowed_account_ids = ["169406897968"]

  default_tags {
    tags = {
      Project   = "afs"
      Env       = "prod"
      ManagedBy = "terraform"
    }
  }
}

variable "alarm_email" {
  description = "Alarm recipient. Locally: alarm.local.auto.tfvars (gitignored). CI: the ALARM_EMAIL Actions variable."
  type        = string
}

locals {
  name       = "afs-prod"
  lambda_zip = "${path.root}/../../../build/lambda.zip"
}

module "network" {
  source = "../../modules/network"

  name              = local.name
  cidr              = "10.21.0.0/16"
  flow_logs_enabled = true
}

module "database" {
  source = "../../modules/database"

  name                     = local.name
  subnet_ids               = module.network.private_subnet_ids
  rds_security_group_id    = module.network.rds_security_group_id
  lambda_security_group_id = module.network.lambda_security_group_id
  lambda_zip               = local.lambda_zip

  # Automated backups only happen while the instance runs during its backup
  # window, which it rarely does now; recovery is replaying the raw archive.
  backup_retention_days = 7
  deletion_protection   = true
  skip_final_snapshot   = false
  apply_immediately     = false # changes wait for the maintenance window
}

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

  since_days       = null  # full dataset
  force_destroy    = false # the raw archive is the replay history (and the backup: see CLAUDE.md)
  schedule_enabled = true  # ingest Wednesdays 07:00, DB sleep check daily 03:00 (America/Chicago)
}

module "frontend" {
  source = "../../modules/frontend"

  name   = local.name
  domain = "austinfood.travispollard.com" # zone created by infra/dns
}

module "monitoring" {
  source = "../../modules/monitoring"

  name        = local.name
  alarm_email = var.alarm_email
  function_names = {
    migrate     = module.database.migrate_function_name
    fetch       = module.ingest.fetch_function_name
    fetch_wcchd = module.ingest.fetch_wcchd_function_name
    load        = module.ingest.load_function_name
    publish     = module.ingest.publish_function_name
  }
  state_machine_arn = module.ingest.state_machine_arn
  db_identifier     = module.database.identifier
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
