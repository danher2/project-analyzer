variable "alert_email" {
  type        = string
  description = "Who gets paged"
}
variable "status_url" { type = string }
variable "pagerduty_token" {
  type      = string
  sensitive = true
}
