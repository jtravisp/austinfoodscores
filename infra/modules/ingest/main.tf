# Ingest pipeline, run by the ingest state machine (state_machines.tf):
#   wake RDS -> migrate -> fetch Lambda (outside VPC) -> S3 raw/ -> load Lambda (VPC) -> RDS
#            -> fetch_wcchd Lambda (outside VPC; Williamson County, geocoded) -> load Lambda again
#            -> publish Lambda (VPC) -> S3 data bucket -> invalidate CloudFront /api/* -> stop RDS
# The database only runs during this (~15 minutes a week); the site reads the published files.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  # Built from the name rather than read with a data source: the
  # aws_ssm_parameter data source would copy the decrypted token into state.
  token_parameter_arn = "arn:aws:ssm:${local.region}:${local.account_id}:parameter${var.token_parameter_name}"
}

# --- Raw snapshot bucket -------------------------------------------------------------------

resource "aws_s3_bucket" "raw" {
  bucket        = "${var.name}-raw-${local.account_id}"
  force_destroy = var.force_destroy # dev: let `terraform destroy` empty it
}

resource "aws_s3_bucket_versioning" "raw" {
  bucket = aws_s3_bucket.raw.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "raw" {
  bucket = aws_s3_bucket.raw.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.raw.arn, "${aws_s3_bucket.raw.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# --- fetch Lambda (outside the VPC: needs the internet, not the database) ----------------------

module "fetch" {
  source = "../lambda_function"

  name        = "${var.name}-fetch"
  handler     = "afs.handlers.fetch.handler"
  zip_path    = var.lambda_zip
  timeout     = 120
  memory_size = 512

  environment = merge(
    {
      RAW_BUCKET  = aws_s3_bucket.raw.bucket
      TOKEN_PARAM = var.token_parameter_name
    },
    var.since_days == null ? {} : { SINCE_DAYS = tostring(var.since_days) },
  )

  # Read one parameter; write only under raw/. (Decrypting with the AWS-managed
  # aws/ssm key needs no KMS statement: its key policy allows use via SSM.)
  policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = local.token_parameter_arn
      },
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.raw.arn}/raw/*"
      },
    ]
  })
}

# --- fetch_wcchd Lambda (outside the VPC: the Williamson County ZIP and geocoders) --------------
#
# Downloads WCCHD's public ZIP, geocodes new addresses (Census batch geocoder,
# then Amazon Location for misses), and writes a raw snapshot like the Austin
# fetch does. Geocodes are cached in this bucket at geocode/wcchd.json, so a
# weekly run only looks up addresses it hasn't seen. The first run geocodes
# ~1,900 addresses (~15 s Census + ~400 Amazon Location calls), hence 300 s.

module "fetch_wcchd" {
  source = "../lambda_function"

  name        = "${var.name}-fetch-wcchd"
  handler     = "afs.handlers.fetch_wcchd.handler"
  zip_path    = var.lambda_zip
  timeout     = 300
  memory_size = 512

  environment = { RAW_BUCKET = aws_s3_bucket.raw.bucket }

  policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = ["${aws_s3_bucket.raw.arn}/raw/*", "${aws_s3_bucket.raw.arn}/geocode/*"]
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.raw.arn}/geocode/*"
      },
      # Without ListBucket, S3 answers a missing key (the first run's cache) with
      # 403 instead of 404, which boto3 can't tell apart from a real denial.
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.raw.arn
        Condition = { StringLike = { "s3:prefix" = ["geocode/*"] } }
      },
      # Amazon Location Places v2 needs no resource of our own: the "provider"
      # ARN is AWS's. Called with IntendedUse=Storage (we keep the results).
      {
        Effect   = "Allow"
        Action   = "geo-places:Geocode"
        Resource = "arn:aws:geo-places:${local.region}::provider/default"
      },
    ]
  })
}

# --- load Lambda (inside the VPC: reaches RDS directly and S3 via the gateway endpoint) -----------

module "load" {
  source = "../lambda_function"

  name        = "${var.name}-load"
  handler     = "afs.handlers.load.handler"
  zip_path    = var.lambda_zip
  timeout     = 120
  memory_size = 512

  environment = merge(var.connection_env, { DB_USER = "afs_loader" })

  vpc = {
    subnet_ids         = var.subnet_ids
    security_group_ids = [var.lambda_security_group_id]
  }

  policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.raw.arn}/raw/*"
      },
      {
        Effect   = "Allow"
        Action   = "rds-db:connect"
        Resource = "${var.dbuser_arn_prefix}/afs_loader"
      },
    ]
  })
}

# --- publish Lambda (inside the VPC: reads RDS, writes the data bucket via the gateway endpoint) --

module "publish" {
  source = "../lambda_function"

  name        = "${var.name}-publish"
  handler     = "afs.handlers.publish.handler"
  zip_path    = var.lambda_zip
  timeout     = 300
  memory_size = 1024 # renders ~6.5k JSON files in memory; more memory also means more CPU

  environment = merge(var.connection_env, {
    DB_USER     = "afs_reader"
    DATA_BUCKET = var.data_bucket
  })

  vpc = {
    subnet_ids         = var.subnet_ids
    security_group_ids = [var.lambda_security_group_id]
  }

  policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${var.data_bucket_arn}/api/*"
      },
      {
        Effect   = "Allow"
        Action   = "rds-db:connect"
        Resource = "${var.dbuser_arn_prefix}/afs_reader"
      },
    ]
  })
}

# --- Schedules (prod) --------------------------------------------------------------------------
#
# Weekly: start the ingest state machine. Daily: the sleep state machine, a
# safety net that stops the database if anything left it running (a failed
# run, a manual `afs remote-db start`, or AWS restarting a stopped instance
# after 7 days, which it always does).

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  count = var.schedule_enabled ? 1 : 0

  name               = "${var.name}-ingest-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

resource "aws_iam_role_policy" "scheduler" {
  count = var.schedule_enabled ? 1 : 0

  name = "start-executions"
  role = aws_iam_role.scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "states:StartExecution"
      Resource = [aws_sfn_state_machine.ingest.arn, aws_sfn_state_machine.sleep.arn]
    }]
  })
}

resource "aws_scheduler_schedule" "ingest" {
  count = var.schedule_enabled ? 1 : 0

  name                         = "${var.name}-weekly-ingest"
  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = "America/Chicago"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_sfn_state_machine.ingest.arn
    role_arn = aws_iam_role.scheduler[0].arn
    input    = jsonencode({})
  }
}

resource "aws_scheduler_schedule" "sleep" {
  count = var.schedule_enabled ? 1 : 0

  name                         = "${var.name}-daily-db-sleep"
  schedule_expression          = var.sleep_schedule_expression
  schedule_expression_timezone = "America/Chicago"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_sfn_state_machine.sleep.arn
    role_arn = aws_iam_role.scheduler[0].arn
    input    = jsonencode({})
  }
}
