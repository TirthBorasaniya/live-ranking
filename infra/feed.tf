# The address of the feed service. Bluesky finds it through the feed's record, so it may change later.
resource "aws_apigatewayv2_api" "feed" {
  name          = var.name
  protocol_type = "HTTP"
}

resource "aws_lambda_function" "feed" {
  function_name = "${var.name}-feed"
  role          = aws_iam_role.function["feed"].arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = 1769 # one full processor, so that a cold start stays far below Bluesky's five seconds
  timeout       = 10

  image_config {
    command = ["live_ranking.aws.web.feed"]
  }

  environment {
    variables = {
      LIVE_RANKING_BUCKET   = aws_s3_bucket.store.id
      LIVE_RANKING_SECRETS  = "/${var.name}"
      LIVE_RANKING_HOSTNAME = trimprefix(aws_apigatewayv2_api.feed.api_endpoint, "https://")
      LIVE_RANKING_FEED_URI = "at://${var.publisher_did}/app.bsky.feed.generator/popular-now"
      LIVE_RANKING_CONTACT  = var.contact
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.function["feed"].name
  }

  depends_on = [aws_iam_role_policy.function, aws_ecr_repository_policy.app]
}

resource "aws_apigatewayv2_integration" "feed" {
  api_id                 = aws_apigatewayv2_api.feed.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.feed.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 10000
}

# Anything else is refused by the gateway and never reaches the function.
resource "aws_apigatewayv2_route" "feed" {
  for_each = toset([
    "GET /.well-known/did.json",
    "GET /xrpc/app.bsky.feed.describeFeedGenerator",
    "GET /xrpc/app.bsky.feed.getFeedSkeleton",
    "POST /xrpc/app.bsky.feed.sendInteractions",
    "GET /privacy",
  ])
  api_id    = aws_apigatewayv2_api.feed.id
  route_key = each.key
  target    = "integrations/${aws_apigatewayv2_integration.feed.id}"
}

resource "aws_apigatewayv2_stage" "feed" {
  api_id      = aws_apigatewayv2_api.feed.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = var.requests_per_second
    throttling_burst_limit = var.requests_per_second * 5
  }
}

resource "aws_lambda_permission" "gateway" {
  statement_id  = "gateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.feed.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.feed.execution_arn}/*/*"
}

# With few readers, most requests would meet a cold function.
resource "aws_scheduler_schedule" "keep_feed_warm" {
  name                = "${var.name}-keep-feed-warm"
  schedule_expression = "rate(5 minutes)"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.feed.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ warm = true })

    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}
