# Alarms -> SNS -> email. Used by prod.
#
# Each alarm watches a symptom someone should act on: the weekly ingest
# failing (as a whole, or one Lambda in it), a schedule failing to start it,
# or the database running hot or out of disk. treat_missing_data =
# notBreaching: no traffic is not a problem, and the database is stopped
# (reporting no metrics at all) except during the weekly ingest.
#
# There is no API alarm: the public API is static files on CloudFront.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

resource "aws_sns_topic" "alerts" {
  name = "${var.name}-alerts"
}

# Email subscriptions stay "PendingConfirmation" until the link in AWS's
# confirmation email is clicked; until then nothing is delivered.
resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

locals {
  actions = [aws_sns_topic.alerts.arn]
}

# Any error from a pipeline Lambda. Load also errors on purpose when more than
# 1% of rows are rejected (an upstream format change). These say *which* step
# failed; the state machine alarm below says the run as a whole failed.
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each = var.function_names

  alarm_name          = "${var.name}-${each.key}-errors"
  alarm_description   = "Lambda ${each.value} reported errors. Check /aws/lambda/${each.value}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# Covers what no Lambda alarm can: the database never waking, the CloudFront
# invalidation failing, or the run timing out.
resource "aws_cloudwatch_metric_alarm" "ingest_failures" {
  for_each = toset(["ExecutionsFailed", "ExecutionsTimedOut"])

  alarm_name          = "${var.name}-ingest-${lower(trimprefix(each.value, "Executions"))}"
  alarm_description   = "The ingest state machine ${lower(trimprefix(each.value, "Executions"))}. Open the failed execution in the Step Functions console."
  namespace           = "AWS/States"
  metric_name         = each.value
  dimensions          = { StateMachineArn = var.state_machine_arn }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# A schedule tried to start a state machine and couldn't (e.g. a broken role),
# which never shows up as an execution failure because none started.
resource "aws_cloudwatch_metric_alarm" "schedule_failures" {
  alarm_name          = "${var.name}-schedule-target-errors"
  alarm_description   = "EventBridge Scheduler could not start the weekly ingest or the daily database sleep."
  namespace           = "AWS/Scheduler"
  metric_name         = "TargetErrorCount"
  dimensions          = { ScheduleGroup = "default" }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.actions
}

resource "aws_cloudwatch_metric_alarm" "rds_cpu" {
  alarm_name          = "${var.name}-rds-cpu"
  alarm_description   = "RDS CPU above 80% for 15 minutes. t4g instances also burn CPU credits."
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  dimensions          = { DBInstanceIdentifier = var.db_identifier }
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

resource "aws_cloudwatch_metric_alarm" "rds_storage" {
  alarm_name          = "${var.name}-rds-free-storage"
  alarm_description   = "Less than 2 GB of RDS storage left."
  namespace           = "AWS/RDS"
  metric_name         = "FreeStorageSpace"
  dimensions          = { DBInstanceIdentifier = var.db_identifier }
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 2 * 1024 * 1024 * 1024
  comparison_operator = "LessThanThreshold"
  # Not "breaching": a stopped instance reports nothing, which is normal here.
  # (Deletion protection guards against the instance actually disappearing.)
  treat_missing_data = "notBreaching"
  alarm_actions      = local.actions
  ok_actions         = local.actions
}

variable "name" {
  type = string
}

variable "alarm_email" {
  type = string
}

variable "function_names" {
  description = "Short label -> Lambda function name, e.g. { fetch = \"afs-prod-fetch\" }."
  type        = map(string)
}

variable "state_machine_arn" {
  description = "The ingest state machine."
  type        = string
}

variable "db_identifier" {
  type = string
}

output "topic_arn" {
  value = aws_sns_topic.alerts.arn
}
