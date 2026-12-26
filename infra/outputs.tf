output "feed_hostname" {
  description = "Host name of the feed service, for \"live-ranking publish --service\"."
  value       = trimprefix(aws_apigatewayv2_api.feed.api_endpoint, "https://")
}

output "bucket" {
  description = "For LIVE_RANKING_BUCKET."
  value       = aws_s3_bucket.store.id
}

output "database" {
  description = "For LIVE_RANKING_DATABASE."
  value       = aws_glue_catalog_database.store.name
}

output "image_repository" {
  value = aws_ecr_repository.app.repository_url
}
