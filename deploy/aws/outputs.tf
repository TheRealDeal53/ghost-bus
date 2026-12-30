output "bucket" {
  value = aws_s3_bucket.data.id
}

output "image_repository" {
  value = aws_ecr_repository.site.repository_url
}

output "site_image" {
  value = var.site_image
}

output "site" {
  value = one(aws_cloudfront_distribution.site[*].domain_name)
}

output "download" {
  description = "Every recording, as the files the training code reads"
  value       = "aws s3 sync s3://${aws_s3_bucket.data.id}/archive packs && ghostbus archive --unpack packs"
}
