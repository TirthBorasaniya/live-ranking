variable "name" {
  description = "Prefix of every resource name, and value of the tag \"project\"."
  type        = string
  default     = "live-ranking"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,24}$", var.name))
    error_message = "Use 3 to 25 lower-case letters, digits and hyphens."
  }
}

variable "region" {
  description = "AWS Region. A Free plan account can only use the one that AWS assigned to it."
  type        = string
  default     = "us-east-2"
}

variable "image_tag" {
  description = "Tag of the container image, which is the commit that it was built from."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{12}$", var.image_tag))
    error_message = "The tag is the first 12 characters of a commit id."
  }
}

variable "publisher_did" {
  description = "Id of the Bluesky account that publishes the feed, such as did:plc:..."
  type        = string

  validation {
    condition     = can(regex("^did:plc:[a-z2-7]{24}$", var.publisher_did))
    error_message = "This is not an account id. It looks like did:plc: and 24 more characters."
  }
}

variable "contact" {
  description = "Bluesky handle that the privacy notice names for questions."
  type        = string
}

variable "alarm_email" {
  description = "Address for alarms and budget warnings. AWS sends a link that has to be confirmed once."
  type        = string
}

variable "jetstream_api_key" {
  description = "Key for the Jetstream archive. It is stored encrypted on AWS and never in the state file."
  type        = string
  sensitive   = true
  ephemeral   = true
}

variable "jetstream_api_key_version" {
  description = "Raise this number to store a new key."
  type        = number
  default     = 1
}

variable "backfill_days" {
  description = "How many days of history to keep complete."
  type        = number
  default     = 90
}

variable "backfill_schedule" {
  description = "How often to look for hours that only the archive has. Every run stops by itself when none is missing."
  type        = string
  default     = "rate(15 minutes)"
}

variable "max_gb" {
  description = "The jobs stop writing when the tables reach this size."
  type        = number
  default     = 200
}

variable "monthly_budget_usd" {
  description = "A warning is sent at 80% of this amount, not counting credits."
  type        = number
  default     = 15
}

variable "requests_per_second" {
  description = "Upper limit for the feed, which bounds what a flood of requests can cost."
  type        = number
  default     = 10
}

variable "allow_teardown" {
  description = "Set to true and apply before \"terraform destroy\". Otherwise stored data keeps it from succeeding."
  type        = bool
  default     = false
}
