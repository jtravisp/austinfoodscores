# The public site: one CloudFront distribution, two private S3 origins, both
# read via Origin Access Control.
#   /*      -> site bucket: the static map (deployed by scripts/deploy_site.py)
#   /api/*  -> data bucket: the read API as static JSON, rewritten after every
#              weekly load by the publish Lambda (see the ingest module)
# Page and API share one origin, so the browser never makes a CORS request.
# Modeled on ../armybandncoer/infra/prod/site.tf.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  custom_domain = var.domain != null
}

# --- site bucket ---------------------------------------------------------------------

resource "aws_s3_bucket" "site" {
  bucket        = "${var.name}-site-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.force_destroy
}

# Deliberately NOT aws_s3_bucket_website_configuration: the website endpoint is
# a separate public HTTP endpoint that can't use OAC. The REST endpoint + OAC is
# what makes "only this distribution can read the bucket" true.
resource "aws_s3_bucket_public_access_block" "site" {
  bucket                  = aws_s3_bucket.site.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "site" {
  bucket = aws_s3_bucket.site.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# A bad deploy is one sync away; versioning makes it recoverable.
resource "aws_s3_bucket_versioning" "site" {
  bucket = aws_s3_bucket.site.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "site" {
  bucket = aws_s3_bucket.site.id
  rule {
    id     = "expire-old-site-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

# Read access for exactly one distribution. The CloudFront service principal is
# shared by every AWS customer; the SourceArn condition is what makes it ours.
resource "aws_s3_bucket_policy" "site" {
  bucket = aws_s3_bucket.site.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowThisDistributionRead"
        Effect    = "Allow"
        Principal = { Service = "cloudfront.amazonaws.com" }
        Action    = "s3:GetObject"
        Resource  = "${aws_s3_bucket.site.arn}/*"
        Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.this.arn } }
      },
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.site.arn, "${aws_s3_bucket.site.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.site]
}

# --- data bucket (/api/*) ------------------------------------------------------------
#
# Separate from the site bucket so a site deploy (which deletes keys it doesn't
# have locally) can never remove API files, and so each writer is scoped to one
# bucket: CI's web-deploy role to the site, the publish Lambda to this one.
# Not versioned: every file is regenerated from the database each week.

resource "aws_s3_bucket" "data" {
  bucket        = "${var.name}-data-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.force_destroy
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Same shape as the site policy, plus ListBucket: without it S3 answers a
# missing key with 403, and the frontend expects 404 for an unknown establishment.
resource "aws_s3_bucket_policy" "data" {
  bucket = aws_s3_bucket.data.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowThisDistributionRead"
        Effect    = "Allow"
        Principal = { Service = "cloudfront.amazonaws.com" }
        Action    = ["s3:GetObject", "s3:ListBucket"]
        Resource  = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
        Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.this.arn } }
      },
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.data]
}

# --- certificate + DNS (prod only: when var.domain is set) -------------------------------

# Found by name, not remote state: infra/dns created it, and the name never changes.
data "aws_route53_zone" "this" {
  count        = local.custom_domain ? 1 : 0
  name         = "${var.domain}."
  private_zone = false
}

# CloudFront only accepts certificates from us-east-1, which is our region anyway.
resource "aws_acm_certificate" "this" {
  count             = local.custom_domain ? 1 : 0
  domain_name       = var.domain
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true # a replacement must validate before the old one detaches
  }
}

resource "aws_route53_record" "cert_validation" {
  for_each = local.custom_domain ? {
    for dvo in aws_acm_certificate.this[0].domain_validation_options : dvo.domain_name => dvo
  } : {}

  zone_id         = data.aws_route53_zone.this[0].zone_id
  name            = each.value.resource_record_name
  type            = each.value.resource_record_type
  ttl             = 60
  records         = [each.value.resource_record_value]
  allow_overwrite = true
}

# Waits until ACM reports the certificate issued, so the distribution never
# references a pending certificate.
resource "aws_acm_certificate_validation" "this" {
  count                   = local.custom_domain ? 1 : 0
  certificate_arn         = aws_acm_certificate.this[0].arn
  validation_record_fqdns = [for r in aws_route53_record.cert_validation : r.fqdn]
}

# Alias records (not CNAMEs): work at a zone apex, free to query, one lookup.
resource "aws_route53_record" "alias" {
  for_each = local.custom_domain ? toset(["A", "AAAA"]) : toset([])

  zone_id = data.aws_route53_zone.this[0].zone_id
  name    = var.domain
  type    = each.value
  alias {
    name                   = aws_cloudfront_distribution.this.domain_name
    zone_id                = aws_cloudfront_distribution.this.hosted_zone_id
    evaluate_target_health = false
  }
}

# --- CloudFront --------------------------------------------------------------------------

# One OAC signs requests to both buckets; each bucket policy decides what it allows.
resource "aws_cloudfront_origin_access_control" "site" {
  name                              = "${var.name}-site"
  description                       = "Signs CloudFront requests to the site bucket"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# AWS-managed policy, looked up by name (its ID means nothing to a reader).
# Used for both buckets: no query strings, cookies, or headers in the key; TTL
# follows each object's Cache-Control. The API files carry s-maxage=86400 and
# the ingest state machine invalidates /api/* after each publish.
data "aws_cloudfront_cache_policy" "static" {
  name = "Managed-CachingOptimized"
}

# The old API Gateway cache policy (Phase 3-5). Terraform tried to delete it
# before moving /api/* off it, and CloudFront refused (CachePolicyInUse), so
# the Phase 6 apply stopped halfway. Forget it instead of deleting it; once the
# distribution no longer uses it, delete afs-prod-api by hand (it costs nothing).
removed {
  from = aws_cloudfront_cache_policy.api
  lifecycle {
    destroy = false
  }
}

# Security headers + our CSP. The CSP text is shared with `afs serve`, so a
# violation shows up locally before it ships.
resource "aws_cloudfront_response_headers_policy" "this" {
  name    = "${var.name}-headers"
  comment = "CSP and security headers for the Austin Food Scores site"

  security_headers_config {
    strict_transport_security {
      access_control_max_age_sec = 63072000
      include_subdomains         = true
      preload                    = false
      override                   = true
    }
    content_type_options {
      override = true
    }
    frame_options {
      frame_option = "DENY"
      override     = true
    }
    referrer_policy {
      # OSM's tile policy expects a Referer; this sends the origin only.
      referrer_policy = "strict-origin-when-cross-origin"
      override        = true
    }
    content_security_policy {
      content_security_policy = trimspace(file("${path.module}/csp.txt"))
      override                = true
    }
  }
}

resource "aws_cloudfront_distribution" "this" {
  enabled             = true
  is_ipv6_enabled     = true
  http_version        = "http2and3"
  comment             = "${var.name} site"
  default_root_object = "index.html"
  aliases             = local.custom_domain ? [var.domain] : []
  price_class         = "PriceClass_100" # North America + Europe edges; our visitors are in Austin

  origin {
    origin_id                = "site"
    domain_name              = aws_s3_bucket.site.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.site.id
  }

  origin {
    origin_id                = "data"
    domain_name              = aws_s3_bucket.data.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.site.id
  }

  default_cache_behavior {
    target_origin_id           = "site"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.static.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.this.id
  }

  # The path is passed through unchanged, so /api/establishments/123 reads the
  # object api/establishments/123. CloudFront gzips/brotlis on the fly
  # (the full map is ~2 MB of JSON, ~250 KB compressed).
  ordered_cache_behavior {
    path_pattern               = "/api/*"
    target_origin_id           = "data"
    viewer_protocol_policy     = "https-only"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.static.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.this.id
  }

  # No custom_error_response: those apply to every origin and would turn an
  # unknown establishment's 404 into an HTML page. The app routes with #hashes,
  # so S3 only ever needs to serve real files.

  viewer_certificate {
    cloudfront_default_certificate = !local.custom_domain
    acm_certificate_arn            = local.custom_domain ? aws_acm_certificate_validation.this[0].certificate_arn : null
    ssl_support_method             = local.custom_domain ? "sni-only" : null
    minimum_protocol_version       = local.custom_domain ? "TLSv1.2_2021" : "TLSv1"
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }
}
