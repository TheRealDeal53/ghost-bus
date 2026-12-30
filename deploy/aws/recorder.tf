# The scheduler's shortest step is a minute. For a poll every 30 seconds, one schedule calls the function at once and a second one
# goes through a queue that holds each message for half a minute. (A function that slept for 30 s would be billed for sleeping.)
data "archive_file" "recorder" {
  type        = "zip"
  source_file = "${path.module}/recorder.py"
  output_path = "${path.module}/.build/recorder.zip"
}

resource "aws_lambda_function" "recorder" {
  for_each         = { poll = { memory = 256, seconds = 25 }, pack = { memory = 1024, seconds = 600 } }
  function_name    = "${local.name}-${each.key}"
  description      = local.functions[each.key]
  role             = aws_iam_role.function[each.key].arn
  runtime          = "python3.14"
  architectures    = ["arm64"]
  handler          = "recorder.${each.key}"
  filename         = data.archive_file.recorder.output_path
  source_code_hash = data.archive_file.recorder.output_base64sha256
  memory_size      = each.value.memory
  timeout          = each.value.seconds
  environment { variables = { BUCKET = aws_s3_bucket.data.id, S3_URL = var.s3_url } }
  depends_on = [aws_cloudwatch_log_group.function, aws_iam_role_policy.function]
}

resource "aws_lambda_function_event_invoke_config" "recorder" {
  for_each                     = aws_lambda_function.recorder
  function_name                = each.value.function_name
  maximum_retry_attempts       = each.key == "poll" ? 1 : 0 # the next pack repeats what the last one could not do
  maximum_event_age_in_seconds = 60                         # a late poll is the next poll
}

resource "aws_sqs_queue" "half_minute" {
  name                       = "${local.name}-half-minute"
  delay_seconds              = 30
  visibility_timeout_seconds = 150
  message_retention_seconds  = 60
}

resource "aws_lambda_event_source_mapping" "half_minute" {
  event_source_arn = aws_sqs_queue.half_minute.arn
  function_name    = aws_lambda_function.recorder["poll"].arn
  batch_size       = 1
  scaling_config { maximum_concurrency = 2 }
}

locals {
  schedules = merge({
    poll-now  = { every = "rate(1 minute)", target = aws_lambda_function.recorder["poll"].arn }
    poll-half = { every = "rate(1 minute)", target = aws_sqs_queue.half_minute.arn }
    pack      = { every = "cron(6 * * * ? *)", target = aws_lambda_function.recorder["pack"].arn }
    }, var.site_image == "" ? {} : {
    look = { every = "rate(5 minutes)", target = aws_lambda_function.site[0].arn } # which trips have a bus: site.py
  })
}

resource "aws_scheduler_schedule" "tick" {
  for_each                     = local.schedules
  name                         = "${local.name}-${each.key}"
  schedule_expression          = each.value.every
  schedule_expression_timezone = "UTC"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = each.value.target
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ from = each.key })
    retry_policy {
      maximum_event_age_in_seconds = 60
      maximum_retry_attempts       = 1
    }
  }
}

data "aws_iam_policy_document" "schedule" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.me.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.schedule.json
}

resource "aws_iam_role_policy" "scheduler" {
  name = "call-our-functions"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = concat(values(aws_lambda_function.recorder)[*].arn, aws_lambda_function.site[*].arn) },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = aws_sqs_queue.half_minute.arn },
    ]
  })
}
