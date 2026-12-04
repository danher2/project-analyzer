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
    key    = "orders/prod/terraform.tfstate"
    region = "us-east-1"
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Environment = "prod", Team = "orders" }
  }
}

module "network" {
  source          = "../../modules/network"
  name            = "orders-prod"
  cidr_block      = "10.30.0.0/16"
  azs             = ["us-east-1a", "us-east-1b"]
  private_subnets = ["10.30.1.0/24", "10.30.2.0/24"]
  public_subnets  = ["10.30.101.0/24", "10.30.102.0/24"]
}

module "database" {
  source         = "../../modules/database"
  name           = "orders-prod"
  subnet_ids     = module.network.private_subnet_ids
  instance_class = "db.r6g.large"
  multi_az       = true
}

module "app" {
  source             = "../../modules/app"
  name               = "orders"
  environment        = "prod"
  image              = var.image
  desired_count      = 4
  domain             = "orders.acme.com"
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
  bucket  = "acme-orders-prod-artifacts"
}
