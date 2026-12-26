resource "aws_sns_topic" "alarms" {
  name = "${var.name}-alarms"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

# A job counts as stopped if no run in this many hours ended well. That covers failing jobs, a broken schedule, and
# functions that are not started at all.
resource "aws_cloudwatch_metric_alarm" "job_stopped" {
  for_each            = { collect = 4, rank = 4, backfill = 24, purge = 24 }
  alarm_name          = "${var.name}-${each.key}-stopped"
  alarm_description   = "The job has not succeeded for ${each.value} hours. See docs/runbook.md."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = each.value
  datapoints_to_alarm = each.value
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  metric_query {
    id          = "succeeded"
    expression  = "runs - errors"
    label       = "Runs that ended well"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { runs = "Invocations", errors = "Errors" }

    content {
      id = metric_query.key

      metric {
        namespace   = "AWS/Lambda"
        metric_name = metric_query.value
        period      = 3600
        stat        = "Sum"
        dimensions  = { FunctionName = aws_lambda_function.job[each.key].function_name }
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "hosts_differ" {
  alarm_name          = "${var.name}-hosts-differ"
  alarm_description   = "The daily comparison of Bluesky's two hosts failed. See docs/runbook.md."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.job["compare"].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "feed_failing" {
  alarm_name          = "${var.name}-feed-failing"
  alarm_description   = "Readers get errors instead of the feed. See docs/runbook.md."
  namespace           = "AWS/ApiGateway"
  metric_name         = "5xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.feed.id }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = 2
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

# The feed is shown even if its log cannot be written. Then this is the only sign.
resource "aws_cloudwatch_log_metric_filter" "history_failing" {
  name           = "${var.name}-history-failing"
  log_group_name = aws_cloudwatch_log_group.function["feed"].name
  pattern        = "{ $.event = \"log failed\" }"

  metric_transformation {
    namespace = var.name
    name      = "PagesNotLogged"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "history_failing" {
  alarm_name          = "${var.name}-history-failing"
  alarm_description   = "The feed cannot record what it shows. See docs/runbook.md."
  namespace           = var.name
  metric_name         = aws_cloudwatch_log_metric_filter.history_failing.metric_transformation[0].name
  statistic           = "Sum"
  period              = 900
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 2
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

# Credits pay for everything on the Free plan, so the budget has to ignore them to show any use at all.
resource "aws_budgets_budget" "monthly" {
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_types {
    include_credit = false
    include_refund = false
  }

  dynamic "notification" {
    for_each = { ACTUAL = 80, FORECASTED = 100 }

    content {
      notification_type          = notification.key
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      comparison_operator        = "GREATER_THAN"
      subscriber_email_addresses = [var.alarm_email]
    }
  }
}
