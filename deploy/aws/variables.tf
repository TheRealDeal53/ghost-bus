variable "region" {
  description = "Where everything runs. The agency's feeds are on S3 too, so any US region is close."
  type        = string
  default     = "us-west-2"
}

variable "email" {
  description = "Who hears about it when the recorder stops, the site fails, or the bill grows."
  type        = string
  validation {
    condition     = can(regex("^[^@ ]+@[^@ ]+\\.[^@ ]+$", var.email))
    error_message = "This must be an email address."
  }
}

variable "budget_usd" {
  description = "Dollars a month that should never be reached. AWS writes to `email` at 80%, and when the forecast passes 100%."
  type        = number
  default     = 5
}

variable "site_image" {
  description = "The site's container image (deploy.sh builds and pushes it). Empty: only the recorder is set up."
  type        = string
  default     = ""
}

variable "s3_url" {
  description = "Only for tests: another S3 than Amazon's, as seen from inside the functions."
  type        = string
  default     = ""
}
