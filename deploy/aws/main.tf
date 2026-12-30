# Ghost Bus on AWS: a recorder that never sleeps, a copy of the site, and alarms for both. Nothing here runs while nothing happens.
#   recorder.tf   feeds -> S3, twice a minute, packed every hour
#   site.tf       the same site as ghost-bus-one.vercel.app, as a container that starts when someone visits
#   watch.tf      emails when recording stops, the site fails or the bill grows
# deploy.sh puts it up, cost.py says what it costs a month, test.py tries it without an AWS account. How to use it: docs/DEPLOY.md, part E.
terraform {
  required_version = ">= 1.10"
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

provider "aws" {
  region = var.region
  default_tags { tags = { app = "ghost-bus" } }
}

data "aws_caller_identity" "me" {}

locals {
  name      = "ghost-bus"
  bucket    = "ghost-bus-${data.aws_caller_identity.me.account_id}"
  functions = { poll = "the feeds, twice a minute", pack = "finished hours, once an hour", site = "the site" }
}

# ------------------------------------------------ one bucket: hot/ (single polls), archive/ (hours), state/ (what the site remembers of today)
resource "aws_s3_bucket" "data" {
  bucket = local.bucket
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    id     = "polls-that-could-not-be-packed"
    status = "Enabled"
    filter { prefix = "hot/" }
    expiration { days = 14 } # two weeks to notice and repair
  }
  rule {
    id     = "yesterdays-memory"
    status = "Enabled"
    filter { prefix = "state/" }
    expiration { days = 9 }
  }
  rule {
    id     = "old-recordings-are-read-once-a-month-at-most"
    status = "Enabled"
    filter { prefix = "archive/" }
    transition {
      days          = 30
      storage_class = "GLACIER_IR" # opens at once, a sixth of the price. Worth it only for files over 128 KB, another reason to pack
    }
  }
}

# ------------------------------------------------ each function may touch its own part of the bucket and nothing else
data "aws_iam_policy_document" "run" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "function" {
  for_each           = local.functions
  name               = "${local.name}-${each.key}"
  description        = each.value
  assume_role_policy = data.aws_iam_policy_document.run.json
}

resource "aws_cloudwatch_log_group" "function" {
  for_each          = local.functions
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 30
}

data "aws_iam_policy_document" "function" {
  for_each = local.functions
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.function[each.key].arn}:*"]
  }
  statement {
    actions   = { poll = ["s3:PutObject"], pack = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], site = ["s3:GetObject", "s3:PutObject"] }[each.key]
    resources = { poll = ["${aws_s3_bucket.data.arn}/hot/*"], pack = ["${aws_s3_bucket.data.arn}/hot/*", "${aws_s3_bucket.data.arn}/archive/*"], site = ["${aws_s3_bucket.data.arn}/state/*"] }[each.key]
  }
  dynamic "statement" {
    for_each = each.key == "poll" ? [] : [1] # without it, "no such file" looks like "forbidden"
    content {
      actions   = ["s3:ListBucket"]
      resources = [aws_s3_bucket.data.arn]
      condition {
        test     = "StringLike"
        variable = "s3:prefix"
        values   = each.key == "site" ? ["state/*"] : ["hot/*", "archive/*"]
      }
    }
  }
  dynamic "statement" {
    for_each = each.key == "poll" ? [1] : []
    content {
      actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
      resources = [aws_sqs_queue.half_minute.arn]
    }
  }
}

resource "aws_iam_role_policy" "function" {
  for_each = local.functions
  name     = "own-files-and-log"
  role     = aws_iam_role.function[each.key].id
  policy   = data.aws_iam_policy_document.function[each.key].json
}
