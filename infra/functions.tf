locals {
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"

  # New accounts may not use more than 3008 MB per function. Minutes are UTC. Each job looks at what is stored and
  # does what is missing, so an extra run does no harm and a missed one is made up for.
  jobs = {
    collect = {
      memory   = 2048
      disk     = 512
      timeout  = 900
      schedule = "cron(3/15 * * * ? *)" # an hour is read as soon as it is over, and three more tries follow
    }
    backfill = {
      memory   = 3008
      disk     = 512
      timeout  = 900
      schedule = var.backfill_schedule
    }
    purge = {
      memory   = 3008
      disk     = 2048
      timeout  = 900
      schedule = "cron(20 2-9 * * ? *)" # one night's work takes several runs
    }
    rank = {
      memory   = 3008
      disk     = 2048
      timeout  = 300
      schedule = "cron(9/15 * * * ? *)"
    }
    compare = {
      memory   = 2048
      disk     = 512
      timeout  = 300
      schedule = "cron(40 12 * * ? *)"
    }
  }

  tables = "${aws_s3_bucket.store.arn}/warehouse/*"

  read_tables = [
    {
      Sid      = "ReadCatalog"
      Effect   = "Allow"
      Action   = ["glue:GetDatabase", "glue:GetTable"]
      Resource = local.catalog
    },
    {
      Sid      = "ReadTables"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = [local.tables]
    },
    {
      # Not limited to a prefix: S3 says "not found" only to callers who may list the whole bucket, and "forbidden" to
      # others. Iceberg asks for files that do not exist yet before it writes them.
      Sid      = "ListFiles"
      Effect   = "Allow"
      Action   = ["s3:ListBucket"]
      Resource = [aws_s3_bucket.store.arn]
    },
  ]
  # Deleting is part of every change: Iceberg removes metadata files that a newer one replaces.
  write_tables = [
    {
      Sid      = "ChangeCatalog"
      Effect   = "Allow"
      Action   = ["glue:CreateTable", "glue:UpdateTable"]
      Resource = local.catalog
    },
    {
      Sid      = "ChangeTables"
      Effect   = "Allow"
      Action   = ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
      Resource = [local.tables]
    },
  ]
  catalog = [
    "arn:aws:glue:${var.region}:${data.aws_caller_identity.current.account_id}:catalog",
    aws_glue_catalog_database.store.arn,
    "arn:aws:glue:${var.region}:${data.aws_caller_identity.current.account_id}:table/${aws_glue_catalog_database.store.name}/*",
  ]

  permissions = {
    collect = concat(local.read_tables, local.write_tables)
    backfill = concat(local.read_tables, local.write_tables, [{
      Sid      = "ReadArchiveKey"
      Effect   = "Allow"
      Action   = ["ssm:GetParameter"]
      Resource = [aws_ssm_parameter.archive_key.arn]
    }])
    purge = concat(local.read_tables, local.write_tables, [
      {
        Sid      = "ReadReaderKey"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [aws_ssm_parameter.reader_key.arn]
      },
      {
        Sid      = "ForgetReaders"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = ["${aws_s3_bucket.store.arn}/readers/*"]
      },
    ])
    rank = concat(local.read_tables, [{
      Sid      = "PublishLists"
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject"]
      Resource = ["${aws_s3_bucket.store.arn}/feed/*"]
    }])
    compare = local.read_tables
    # This one answers the internet. It can add to the reading history, but neither read nor list it.
    feed = [
      {
        Sid      = "ReadLists"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["${aws_s3_bucket.store.arn}/feed/*"]
      },
      {
        Sid      = "WriteReadingHistory"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = ["${aws_s3_bucket.store.arn}/readers/*"]
      },
      {
        Sid      = "ReadReaderKey"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [aws_ssm_parameter.reader_key.arn]
      },
    ]
  }

  functions = toset(concat(keys(local.jobs), ["feed"]))
}

resource "aws_cloudwatch_log_group" "function" {
  for_each          = local.functions
  name              = "/aws/lambda/${var.name}-${each.key}"
  retention_in_days = 30
}

resource "aws_iam_role" "function" {
  for_each = local.functions
  name     = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "function" {
  for_each = local.functions
  name     = "work"
  role     = aws_iam_role.function[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.permissions[each.key], [{
      Sid      = "WriteOwnLog"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = ["${aws_cloudwatch_log_group.function[each.key].arn}:*"]
    }])
  })
}

resource "aws_ecr_repository_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "LambdaReadsImages"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
      Condition = {
        StringLike = {
          "aws:sourceArn" = "arn:aws:lambda:${var.region}:${data.aws_caller_identity.current.account_id}:function:${var.name}-*"
        }
      }
    }]
  })
}

resource "aws_lambda_function" "job" {
  for_each      = local.jobs
  function_name = "${var.name}-${each.key}"
  role          = aws_iam_role.function[each.key].arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = each.value.memory
  timeout       = each.value.timeout

  # Queries that need more memory than they may use continue on disk.
  ephemeral_storage {
    size = each.value.disk
  }

  image_config {
    command = ["live_ranking.aws.jobs.${each.key}"]
  }

  environment {
    variables = {
      LIVE_RANKING_BUCKET   = aws_s3_bucket.store.id
      LIVE_RANKING_DATABASE = aws_glue_catalog_database.store.name
      LIVE_RANKING_SECRETS  = "/${var.name}"
      LIVE_RANKING_MAX_GB   = var.max_gb
      LIVE_RANKING_DAYS     = var.backfill_days
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.function[each.key].name
  }

  depends_on = [aws_iam_role_policy.function, aws_ecr_repository_policy.app]
}

# The next scheduled run repeats what failed. A retry of the same call would only overlap with it.
resource "aws_lambda_function_event_invoke_config" "job" {
  for_each                     = local.jobs
  function_name                = aws_lambda_function.job[each.key].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 600
}

resource "aws_iam_role" "scheduler" {
  name = "${var.name}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler" {
  name = "start-functions"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = concat([for job in aws_lambda_function.job : job.arn], [aws_lambda_function.feed.arn])
    }]
  })
}

resource "aws_scheduler_schedule" "job" {
  for_each            = local.jobs
  name                = "${var.name}-${each.key}"
  schedule_expression = each.value.schedule

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.job[each.key].arn
    role_arn = aws_iam_role.scheduler.arn
    input    = "{}"

    retry_policy {
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 600
    }
  }
}
