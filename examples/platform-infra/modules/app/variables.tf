variable "name" { type = string }
variable "environment" {
  type        = string
  description = "review, test or prod"
}
variable "image" {
  type        = string
  description = "Container image with tag"
}
variable "desired_count" {
  type    = number
  default = 1
}
variable "domain" {
  type        = string
  description = "Public hostname for the service"
}
variable "zone_id" { type = string }
variable "certificate_arn" { type = string }
variable "vpc_id" { type = string }
variable "public_subnet_ids" { type = list(string) }
variable "private_subnet_ids" { type = list(string) }
variable "db_host" { type = string }
variable "log_retention_days" {
  type    = number
  default = 14
}
