# Checks what would be created, with made-up AWS answers. Needs no account and creates nothing on AWS.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "live-ranking-test"
      arn = "arn:aws:s3:::live-ranking-test"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/live-ranking-test" }
  }
  mock_resource "aws_lambda_function" {
    defaults = {
      arn        = "arn:aws:lambda:us-east-2:123456789012:function:live-ranking-test"
      invoke_arn = "arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/arn/invocations"
    }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/live-ranking-test" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-2:123456789012:live-ranking-alarms" }
  }
  mock_resource "aws_ssm_parameter" {
    defaults = { arn = "arn:aws:ssm:us-east-2:123456789012:parameter/live-ranking/test" }
  }
  mock_resource "aws_glue_catalog_database" {
    defaults = { arn = "arn:aws:glue:us-east-2:123456789012:database/live_ranking" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { repository_url = "123456789012.dkr.ecr.us-east-2.amazonaws.com/live-ranking" }
  }
  mock_resource "aws_apigatewayv2_api" {
    defaults = {
      id            = "abc123"
      api_endpoint  = "https://abc123.execute-api.us-east-2.amazonaws.com"
      execution_arn = "arn:aws:execute-api:us-east-2:123456789012:abc123"
    }
  }
}

variables {
  image_tag         = "0123456789ab"
  publisher_did     = "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa" # pragma: allowlist secret
  contact           = "operator.test"
  alarm_email       = "operator@example.com"
  jetstream_api_key = "test" # pragma: allowlist secret
}

run "storage_is_private_and_forgets" {
  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.store.block_public_acls,
      aws_s3_bucket_public_access_block.store.block_public_policy,
      aws_s3_bucket_public_access_block.store.ignore_public_acls,
      aws_s3_bucket_public_access_block.store.restrict_public_buckets,
    ])
    error_message = "The bucket must not be public."
  }

  assert {
    condition     = one([for rule in aws_s3_bucket_lifecycle_configuration.store.rule : rule.expiration[0].days if rule.id == "reading-history"]) == 90
    error_message = "The privacy notice promises that the reading history is deleted after 90 days."
  }

  assert {
    condition     = one([for rule in aws_s3_bucket_lifecycle_configuration.store.rule : rule.noncurrent_version_expiration[0].noncurrent_days if rule.id == "replaced-and-deleted-files"]) == 1
    error_message = "Deleted data must not stay as an old version."
  }
}

run "functions_fit_a_new_account" {
  assert {
    condition     = alltrue([for job in aws_lambda_function.job : job.memory_size <= 3008 && job.timeout <= 900])
    error_message = "New accounts may not use more than 3008 MB per function."
  }

  assert {
    condition     = alltrue([for job in aws_lambda_function_event_invoke_config.job : job.maximum_retry_attempts == 0])
    error_message = "A retry would overlap with the next scheduled run."
  }
}

run "permissions_are_narrow" {
  assert {
    condition = alltrue(flatten([
      for policy in aws_iam_role_policy.function : [
        for statement in jsondecode(policy.policy).Statement : [
          for name in concat(statement.Action, statement.Resource) : name != "*" && !endswith(name, ":*") || startswith(name, "arn:aws:logs:")
        ]
      ]
    ]))
    error_message = "No function may do everything, or anything to everything."
  }

  assert {
    condition = length([
      for statement in jsondecode(aws_iam_role_policy.function["feed"].policy).Statement : statement
      if contains(statement.Action, "s3:ListBucket") || (contains(statement.Action, "s3:GetObject") && anytrue([for name in statement.Resource : strcontains(name, "readers")]))
    ]) == 0
    error_message = "The function that answers the internet must not be able to read the reading history."
  }
}

run "stored_data_survives_a_destroy_by_mistake" {
  assert {
    condition     = !aws_s3_bucket.store.force_destroy && !aws_ecr_repository.app.force_delete
    error_message = "Destroying must fail while there is data, unless allow_teardown is set."
  }
}

run "teardown_removes_everything" {
  variables {
    allow_teardown = true
  }

  assert {
    condition     = aws_s3_bucket.store.force_destroy && aws_ecr_repository.app.force_delete
    error_message = "With allow_teardown, nothing may keep the destroy from finishing."
  }
}

run "bad_settings_are_refused" {
  command = plan

  variables {
    image_tag     = "latest"
    publisher_did = "operator.test"
  }

  expect_failures = [var.image_tag, var.publisher_did]
}
