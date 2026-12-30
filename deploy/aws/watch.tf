# Silence is the failure to look for: a recorder that has stopped does not report an error.
resource "aws_sns_topic" "trouble" {
  name = "${local.name}-trouble"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.trouble.arn
  protocol  = "email"
  endpoint  = var.email
}

resource "aws_cloudwatch_metric_alarm" "recording" {
  alarm_name          = "${local.name}-is-not-recording"
  alarm_description   = "Fewer than 12 good polls in 10 minutes; there should be 20. Read the log of ghost-bus-poll."
  comparison_operator = "LessThanThreshold"
  threshold           = 12
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.trouble.arn]
  ok_actions          = [aws_sns_topic.trouble.arn]
  metric_query {
    id          = "good"
    expression  = "FILL(runs, 0) - FILL(errors, 0)"
    label       = "polls that worked"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = { runs = "Invocations", errors = "Errors" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/Lambda"
        metric_name = metric_query.value
        dimensions  = { FunctionName = aws_lambda_function.recorder["poll"].function_name }
        period      = 600
        stat        = "Sum"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "errors" {
  for_each            = merge({ pack = { function = aws_lambda_function.recorder["pack"].function_name, periods = 3, threshold = 1 } }, { for f in aws_lambda_function.site : "site" => { function = f.function_name, periods = 2, threshold = 5 } })
  alarm_name          = "${local.name}-${each.key}-fails"
  alarm_description   = "Read the log of ${each.value.function}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value.function }
  statistic           = "Sum"
  period              = 3600
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.threshold
  evaluation_periods  = each.value.periods
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.trouble.arn]
}

resource "aws_budgets_budget" "month" {
  name         = local.name
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  dynamic "notification" {
    for_each = { ACTUAL = 80, FORECASTED = 100 }
    content {
      notification_type          = notification.key
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      comparison_operator        = "GREATER_THAN"
      subscriber_email_addresses = [var.email]
    }
  }
}
