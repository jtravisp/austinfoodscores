variable "name" {
  type = string
}

variable "domain" {
  description = "Custom domain with a Route 53 zone of the same name (prod). null = use the *.cloudfront.net domain (dev)."
  type        = string
  default     = null
}

variable "force_destroy" {
  description = "Allow destroying the site and data buckets with objects in them (dev)."
  type        = bool
  default     = false
}
