terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.40"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
  backend "s3" {
    bucket = "acme-terraform-state"
    key    = "orders/review/terraform.tfstate"
    region = "us-east-1"
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Environment = "review", Team = "orders" }
  }
}

module "network" {
  source          = "../../modules/network"
  name            = "orders-review"
  cidr_block      = "10.10.0.0/16"
  azs             = ["us-east-1a", "us-east-1b"]
  private_subnets = ["10.10.1.0/24", "10.10.2.0/24"]
  public_subnets  = ["10.10.101.0/24", "10.10.102.0/24"]
}

module "database" {
  source         = "../../modules/database"
  name           = "orders-review"
  subnet_ids     = module.network.private_subnet_ids
  instance_class = "db.t3.micro"
  multi_az       = false
}

module "app" {
  source             = "../../modules/app"
  name               = "orders"
  environment        = "review"
  image              = var.image
  desired_count      = 1
  domain             = "orders.review.acme.internal"
  zone_id            = var.zone_id
  certificate_arn    = var.certificate_arn
  vpc_id             = module.network.vpc_id
  public_subnet_ids  = module.network.public_subnet_ids
  private_subnet_ids = module.network.private_subnet_ids
  db_host            = module.database.endpoint
}

module "artifacts_bucket" {
  source  = "terraform-aws-modules/s3-bucket/aws"
  version = "4.1.0"
  bucket  = "acme-orders-review-artifacts"
}
