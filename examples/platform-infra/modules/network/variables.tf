variable "name" {
  type        = string
  description = "Prefix for all network resources"
}
variable "cidr_block" {
  type        = string
  description = "VPC CIDR range"
  default     = "10.0.0.0/16"
}
variable "private_subnets" { type = list(string) }
variable "public_subnets" {
  type    = list(string)
  default = []
}
variable "azs" { type = list(string) }
variable "tags" {
  type    = map(string)
  default = {}
}
