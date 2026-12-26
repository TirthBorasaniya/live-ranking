resource "aws_s3_bucket" "store" {
  bucket_prefix = "${var.name}-"
  force_destroy = var.allow_teardown

  # Terraform removes these only after the bucket. So if a full bucket stops a "terraform destroy" that was a mistake,
  # what gives its content a meaning is still there, and another "terraform apply" repairs the rest.
  depends_on = [aws_glue_catalog_database.store, aws_ssm_parameter.reader_key]
}

resource "aws_s3_bucket_public_access_block" "store" {
  bucket                  = aws_s3_bucket.store.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "store" {
  bucket = aws_s3_bucket.store.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyEncryptedConnections"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.store.arn, "${aws_s3_bucket.store.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.store]
}

# A mistake in the code that removes files can be undone for a day. After that, deleted data is really gone.
resource "aws_s3_bucket_versioning" "store" {
  bucket = aws_s3_bucket.store.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "store" {
  bucket = aws_s3_bucket.store.id

  rule {
    id     = "replaced-and-deleted-files"
    status = "Enabled"
    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  rule {
    id     = "reading-history"
    status = "Enabled"
    filter {
      prefix = "readers/"
    }

    expiration {
      days = 90
    }
  }

  rule {
    id     = "old-lists"
    status = "Enabled"
    filter {
      prefix = "feed/popular/versions/"
    }

    expiration {
      days = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.store]
}

# The jobs create the tables. Deleting the database deletes them too.
resource "aws_glue_catalog_database" "store" {
  name = replace(var.name, "-", "_")

  create_table_default_permission {
    permissions = ["ALL"]

    principal {
      data_lake_principal_identifier = "IAM_ALLOWED_PRINCIPALS"
    }
  }
}

resource "aws_ecr_repository" "app" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = var.allow_teardown

  image_scanning_configuration {
    scan_on_push = true
  }
}

# Older images allow a quick return to the version before.
resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last five images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 5 }
      action       = { type = "expire" }
    }]
  })
}

# Neither value is written to the state file.
ephemeral "random_password" "reader_key" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "reader_key" {
  name             = "/${var.name}/reader-key"
  description      = "Turns account ids of readers into codes. Without it, the reading history cannot be linked to accounts."
  type             = "SecureString"
  value_wo         = ephemeral.random_password.reader_key.result
  value_wo_version = 1
}

resource "aws_ssm_parameter" "archive_key" {
  name             = "/${var.name}/jetstream-api-key"
  description      = "Key for the Jetstream archive"
  type             = "SecureString"
  value_wo         = var.jetstream_api_key
  value_wo_version = var.jetstream_api_key_version
}
