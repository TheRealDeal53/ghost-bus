# The whole site in one function. CloudFront in front keeps copies, so most visits never reach it, and a visit costs nothing while nobody comes.
resource "aws_ecr_repository" "site" {
  name                 = local.name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "site" {
  repository = aws_ecr_repository.site.name
  policy     = jsonencode({ rules = [{ rulePriority = 1, description = "keep the last three, to go back to", selection = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 3 }, action = { type = "expire" } }] })
}

resource "aws_lambda_function" "site" {
  count         = var.site_image == "" ? 0 : 1
  function_name = "${local.name}-site"
  description   = local.functions.site
  role          = aws_iam_role.function["site"].arn
  package_type  = "Image"
  image_uri     = var.site_image
  architectures = ["arm64"]
  memory_size   = 1769 # one whole processor; with less, the first answer after a quiet time takes too long
  timeout       = 30
  environment { variables = { BUCKET = aws_s3_bucket.data.id, S3_URL = var.s3_url } }
  depends_on = [aws_cloudwatch_log_group.function, aws_iam_role_policy.function]
}

resource "aws_lambda_function_url" "site" {
  count              = length(aws_lambda_function.site)
  function_name      = aws_lambda_function.site[0].function_name
  authorization_type = "NONE" # a public site. (Signed requests between CloudFront and the function would need every visitor's POST to carry a hash.)
}

resource "aws_lambda_permission" "site" {
  for_each                 = length(aws_lambda_function.site) == 0 ? {} : { open = "lambda:InvokeFunctionUrl", run = "lambda:InvokeFunction" }
  function_name            = aws_lambda_function.site[0].function_name
  statement_id             = "anyone-by-url-${each.key}"
  action                   = each.value
  principal                = "*"
  function_url_auth_type   = each.key == "open" ? "NONE" : null
  invoked_via_function_url = each.key == "run" ? true : null
}

resource "aws_cloudfront_cache_policy" "site" {
  count       = length(aws_lambda_function.site)
  name        = local.name
  comment     = "What the site says about each answer goes; pages and scripts, which say nothing, for a minute"
  min_ttl     = 0
  default_ttl = 60
  max_ttl     = 604800
  parameters_in_cache_key_and_forwarded_to_origin {
    enable_accept_encoding_gzip   = true
    enable_accept_encoding_brotli = true
    cookies_config { cookie_behavior = "none" }
    headers_config { header_behavior = "none" }
    query_strings_config { query_string_behavior = "all" }
  }
}

resource "aws_cloudfront_distribution" "site" {
  count           = length(aws_lambda_function.site)
  enabled         = true
  comment         = "Ghost Bus"
  http_version    = "http2and3"
  is_ipv6_enabled = true
  price_class     = "PriceClass_100"
  origin {
    origin_id   = "site"
    domain_name = trimsuffix(trimprefix(aws_lambda_function_url.site[0].function_url, "https://"), "/")
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }
  default_cache_behavior {
    target_origin_id         = "site"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    compress                 = true
    cache_policy_id          = aws_cloudfront_cache_policy.site[0].id
    origin_request_policy_id = "b689b0a8-53d0-40ab-baf2-68738e2966ac" # AWS's own "AllViewerExceptHostHeader"
  }
  restrictions {
    geo_restriction { restriction_type = "none" }
  }
  viewer_certificate { cloudfront_default_certificate = true }
}
