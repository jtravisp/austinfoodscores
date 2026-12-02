output "raw_bucket" {
  value = aws_s3_bucket.raw.bucket
}

output "fetch_function_name" {
  value = module.fetch.function_name
}

output "fetch_wcchd_function_name" {
  value = module.fetch_wcchd.function_name
}

output "load_function_name" {
  value = module.load.function_name
}

output "publish_function_name" {
  value = module.publish.function_name
}

output "state_machine_arn" {
  value = aws_sfn_state_machine.ingest.arn
}

output "sleep_state_machine_arn" {
  value = aws_sfn_state_machine.sleep.arn
}
