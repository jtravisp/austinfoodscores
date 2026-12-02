# Step Functions: the database is only awake while the ingest needs it.
#
# ingest (weekly, or `afs remote-ingest`; also run by CI after a prod apply):
#
#   InitWake -> DescribeDb -> [stopped] StartDb -> WaitForDb -> CountWait -> DescribeDb ... -> [available]
#   -> Migrate -> Fetch -> Load -> FetchWcchd -> LoadWcchd -> Publish -> Invalidate -> StopDb -> CheckWcchd -> Done
#   Any step from Migrate on fails -> StopDbAfterFailure -> Failed (so a failure never leaves it running),
#   except the Williamson County steps: their failure is caught, Austin's data is still published,
#   and CheckWcchd fails the execution at the end (so the alarm fires).
#
# sleep (daily safety net): DescribeDb -> [available] StopDb, otherwise nothing.
#
# Standard workflows: ~30 state transitions a week, well inside the 4,000/month
# free tier. Execution history (inputs, outputs, errors per step) is kept 90 days.
#
# AWS SDK integrations (aws-sdk:rds:...) use the Java SDK v2 spelling of field
# names: DbInstanceIdentifier, DbInstances, DbInstanceStatus (not DBInstance...).

locals {
  lambda_retry = {
    ErrorEquals     = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"]
    IntervalSeconds = 2
    MaxAttempts     = 3
    BackoffRate     = 2
  }

  # The first connections after a cold start can be refused while the instance settles.
  db_connect_retry = {
    ErrorEquals     = ["OperationalError"]
    IntervalSeconds = 30
    MaxAttempts     = 3
    BackoffRate     = 1
  }

  # StopDBInstance is refused while RDS is busy (e.g. 'backing-up' just after a start).
  stop_retry = {
    ErrorEquals     = ["Rds.InvalidDbInstanceStateException"]
    IntervalSeconds = 60
    MaxAttempts     = 15
    BackoffRate     = 1
  }

  on_failure = [{
    ErrorEquals = ["States.ALL"]
    ResultPath  = "$.error"
    Next        = "StopDbAfterFailure"
  }]

  wcchd_failure = [{
    ErrorEquals = ["States.ALL"]
    ResultPath  = "$.wcchd_error"
    Next        = "Publish"
  }]

  # A stopped db.t4g.micro takes ~5-10 minutes to start; give up after 30.
  max_wake_polls = 30

  ingest_definition = {
    Comment        = "Wake the database, migrate, fetch, load, publish the static API, then stop the database."
    StartAt        = "InitWake"
    TimeoutSeconds = 3600
    States = {
      InitWake = {
        Type       = "Pass"
        Result     = { polls = 0 }
        ResultPath = "$.wake"
        Next       = "DescribeDb"
      }
      DescribeDb = {
        Type           = "Task"
        Resource       = "arn:aws:states:::aws-sdk:rds:describeDBInstances"
        Parameters     = { DbInstanceIdentifier = var.db_identifier }
        ResultSelector = { "status.$" = "$.DbInstances[0].DbInstanceStatus" }
        ResultPath     = "$.db"
        Next           = "DbReady"
      }
      DbReady = {
        Type = "Choice"
        Choices = [
          { Variable = "$.db.status", StringEquals = "available", Next = "Migrate" },
          { Variable = "$.db.status", StringEquals = "stopped", Next = "StartDb" },
          { Variable = "$.wake.polls", NumericGreaterThanEquals = local.max_wake_polls, Next = "DbNeverAvailable" },
        ]
        Default = "WaitForDb" # starting, stopping, backing-up, ...
      }
      StartDb = {
        Type       = "Task"
        Resource   = "arn:aws:states:::aws-sdk:rds:startDBInstance"
        Parameters = { DbInstanceIdentifier = var.db_identifier }
        ResultPath = null
        Next       = "WaitForDb"
      }
      WaitForDb = {
        Type    = "Wait"
        Seconds = 60
        Next    = "CountWait"
      }
      CountWait = {
        Type       = "Pass"
        Parameters = { "polls.$" = "States.MathAdd($.wake.polls, 1)" }
        ResultPath = "$.wake"
        Next       = "DescribeDb"
      }
      # Not routed through StopDbAfterFailure: a database stuck mid-transition
      # can't be stopped yet. The daily sleep schedule stops it later.
      DbNeverAvailable = {
        Type  = "Fail"
        Error = "DbNeverAvailable"
        Cause = "The database did not become available within ${local.max_wake_polls} minutes."
      }

      Migrate = {
        Type       = "Task"
        Resource   = "arn:aws:states:::lambda:invoke"
        Parameters = { FunctionName = var.migrate_function_arn, Payload = {} }
        ResultPath = null
        Retry      = [local.lambda_retry, local.db_connect_retry]
        Catch      = local.on_failure
        Next       = "Fetch"
      }
      Fetch = {
        Type           = "Task"
        Resource       = "arn:aws:states:::lambda:invoke"
        Parameters     = { FunctionName = module.fetch.arn, Payload = {} }
        ResultSelector = { "bucket.$" = "$.Payload.bucket", "key.$" = "$.Payload.key" }
        ResultPath     = "$.snapshot"
        # One retry covers a transient Socrata or network error.
        Retry = [local.lambda_retry, { ErrorEquals = ["States.TaskFailed"], IntervalSeconds = 60, MaxAttempts = 1 }]
        Catch = local.on_failure
        Next  = "Load"
      }
      Load = {
        Type           = "Task"
        Resource       = "arn:aws:states:::lambda:invoke"
        Parameters     = { FunctionName = module.load.arn, "Payload.$" = "$.snapshot" }
        ResultSelector = { "runs.$" = "$.Payload" }
        ResultPath     = "$.load"
        Retry          = [local.lambda_retry, local.db_connect_retry]
        Catch          = local.on_failure
        Next           = "FetchWcchd"
      }

      # Williamson County (WCCHD). A failure here mustn't hold back Austin's
      # data, so it's caught into $.wcchd_error and the run carries on to
      # Publish; CheckWcchd then fails the execution after the DB is stopped,
      # so the ingest alarm still fires.
      FetchWcchd = {
        Type           = "Task"
        Resource       = "arn:aws:states:::lambda:invoke"
        Parameters     = { FunctionName = module.fetch_wcchd.arn, Payload = {} }
        ResultSelector = { "bucket.$" = "$.Payload.bucket", "key.$" = "$.Payload.key" }
        ResultPath     = "$.wcchd_snapshot"
        Retry          = [local.lambda_retry, { ErrorEquals = ["States.TaskFailed"], IntervalSeconds = 60, MaxAttempts = 1 }]
        Catch          = local.wcchd_failure
        Next           = "LoadWcchd"
      }
      LoadWcchd = {
        Type           = "Task"
        Resource       = "arn:aws:states:::lambda:invoke"
        Parameters     = { FunctionName = module.load.arn, "Payload.$" = "$.wcchd_snapshot" }
        ResultSelector = { "runs.$" = "$.Payload" }
        ResultPath     = "$.wcchd_load"
        Retry          = [local.lambda_retry, local.db_connect_retry]
        Catch          = local.wcchd_failure
        Next           = "Publish"
      }
      # Runs even when the load was 'skipped': the decliner window moves with the
      # calendar, and a code change may have changed the response shape.
      Publish = {
        Type           = "Task"
        Resource       = "arn:aws:states:::lambda:invoke"
        Parameters     = { FunctionName = module.publish.arn, Payload = {} }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.publish"
        Retry          = [local.lambda_retry, local.db_connect_retry]
        Catch          = local.on_failure
        Next           = "Invalidate"
      }
      # Called from here, not from the publish Lambda: that one is in the VPC,
      # which has no route to the CloudFront API.
      Invalidate = {
        Type     = "Task"
        Resource = "arn:aws:states:::aws-sdk:cloudfront:createInvalidation"
        Parameters = {
          DistributionId = var.distribution_id
          InvalidationBatch = {
            "CallerReference.$" = "$$.Execution.Name"
            Paths               = { Quantity = 1, Items = ["/api/*"] }
          }
        }
        ResultPath = null
        Catch      = local.on_failure
        Next       = "StopDb"
      }
      StopDb = {
        Type       = "Task"
        Resource   = "arn:aws:states:::aws-sdk:rds:stopDBInstance"
        Parameters = { DbInstanceIdentifier = var.db_identifier }
        ResultPath = null
        Retry      = [local.stop_retry]
        Next       = "CheckWcchd"
      }
      CheckWcchd = {
        Type    = "Choice"
        Choices = [{ Variable = "$.wcchd_error", IsPresent = true, Next = "WcchdFailed" }]
        Default = "Done"
      }
      WcchdFailed = {
        Type      = "Fail"
        ErrorPath = "$.wcchd_error.Error"
        CausePath = "$.wcchd_error.Cause"
      }
      Done = { Type = "Succeed" }

      StopDbAfterFailure = {
        Type       = "Task"
        Resource   = "arn:aws:states:::aws-sdk:rds:stopDBInstance"
        Parameters = { DbInstanceIdentifier = var.db_identifier }
        ResultPath = null
        Retry      = [local.stop_retry]
        # Report the original failure even if the stop fails too (the daily sleep retries it).
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "Failed" }]
        Next  = "Failed"
      }
      Failed = {
        Type      = "Fail"
        ErrorPath = "$.error.Error"
        CausePath = "$.error.Cause"
      }
    }
  }

  sleep_definition = {
    Comment = "Stop the database if it is running (daily safety net)."
    StartAt = "DescribeDb"
    States = {
      DescribeDb = {
        Type           = "Task"
        Resource       = "arn:aws:states:::aws-sdk:rds:describeDBInstances"
        Parameters     = { DbInstanceIdentifier = var.db_identifier }
        ResultSelector = { "status.$" = "$.DbInstances[0].DbInstanceStatus" }
        ResultPath     = "$.db"
        Next           = "Running"
      }
      Running = {
        Type    = "Choice"
        Choices = [{ Variable = "$.db.status", StringEquals = "available", Next = "StopDb" }]
        Default = "AlreadyAsleep"
      }
      StopDb = {
        Type       = "Task"
        Resource   = "arn:aws:states:::aws-sdk:rds:stopDBInstance"
        Parameters = { DbInstanceIdentifier = var.db_identifier }
        ResultPath = null
        Retry      = [local.stop_retry]
        End        = true
      }
      AlreadyAsleep = { Type = "Succeed" }
    }
  }
}

# --- IAM: one role per state machine, each with only what its steps call ----------------

data "aws_iam_policy_document" "states_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "ingest" {
  name               = "${var.name}-ingest-sfn"
  assume_role_policy = data.aws_iam_policy_document.states_assume.json
}

resource "aws_iam_role_policy" "ingest" {
  name = "ingest"
  role = aws_iam_role.ingest.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = [var.migrate_function_arn, module.fetch.arn, module.fetch_wcchd.arn, module.load.arn, module.publish.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["rds:DescribeDBInstances", "rds:StartDBInstance", "rds:StopDBInstance"]
        Resource = var.db_arn
      },
      {
        Effect   = "Allow"
        Action   = "cloudfront:CreateInvalidation"
        Resource = var.distribution_arn
      },
    ]
  })
}

resource "aws_iam_role" "sleep" {
  name               = "${var.name}-db-sleep-sfn"
  assume_role_policy = data.aws_iam_policy_document.states_assume.json
}

resource "aws_iam_role_policy" "sleep" {
  name = "sleep"
  role = aws_iam_role.sleep.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["rds:DescribeDBInstances", "rds:StopDBInstance"]
      Resource = var.db_arn
    }]
  })
}

# --- state machines ------------------------------------------------------------------------

resource "aws_sfn_state_machine" "ingest" {
  name       = "${var.name}-ingest"
  role_arn   = aws_iam_role.ingest.arn
  definition = jsonencode(local.ingest_definition)
}

resource "aws_sfn_state_machine" "sleep" {
  name       = "${var.name}-db-sleep"
  role_arn   = aws_iam_role.sleep.arn
  definition = jsonencode(local.sleep_definition)
}
