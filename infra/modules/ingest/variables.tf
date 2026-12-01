variable "name" {
  type = string
}

variable "lambda_zip" {
  type = string
}

variable "subnet_ids" {
  type = list(string)
}

variable "lambda_security_group_id" {
  type = string
}

variable "connection_env" {
  description = "DB_HOST/DB_PORT/DB_NAME from the database module."
  type        = map(string)
}

variable "dbuser_arn_prefix" {
  type = string
}

variable "token_parameter_name" {
  description = "SSM parameter holding the Socrata app token (created by bootstrap)."
  type        = string
  default     = "/afs/socrata-app-token"
}

variable "since_days" {
  description = "Only fetch inspections from the last N days (dev: 90). null = full dataset."
  type        = number
  default     = null
}

variable "force_destroy" {
  description = "Allow destroying the raw bucket while it still has objects (dev only)."
  type        = bool
  default     = false
}

variable "schedule_enabled" {
  description = "Weekly ingest + daily DB sleep schedules (prod). Without them, run `afs remote-ingest`."
  type        = bool
  default     = false
}

variable "schedule_expression" {
  description = "In America/Chicago time. Default: Wednesdays 07:00, the day after the city's Tuesday publishes."
  type        = string
  default     = "cron(0 7 ? * WED *)"
}

variable "sleep_schedule_expression" {
  description = "In America/Chicago time. When the safety net stops a database left running. Default: daily 03:00."
  type        = string
  default     = "cron(0 3 * * ? *)"
}

# --- database (woken, migrated, and stopped by the state machine) ---

variable "db_identifier" {
  type = string
}

variable "db_arn" {
  type = string
}

variable "migrate_function_arn" {
  type = string
}

# --- where the publish step writes, and what it invalidates (frontend module) ---

variable "data_bucket" {
  type = string
}

variable "data_bucket_arn" {
  type = string
}

variable "distribution_id" {
  type = string
}

variable "distribution_arn" {
  type = string
}
