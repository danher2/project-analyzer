# Order processing workflow: a Step Functions state machine that calls three Lambdas.
terraform {
  required_version = ">= 1.5"
  backend "s3" {
    key = "orders-workflow/terraform.tfstate"
  }
}

resource "aws_lambda_function" "validate" {
  function_name = "orders-validate"
  role          = aws_iam_role.lambda.arn
  handler       = "main"
  runtime       = "provided.al2023"
}

resource "aws_lambda_function" "charge" {
  function_name = "orders-charge"
  role          = aws_iam_role.lambda.arn
  handler       = "main"
  runtime       = "provided.al2023"
}

resource "aws_lambda_function" "notify" {
  function_name = "orders-notify"
  role          = aws_iam_role.lambda.arn
  handler       = "main"
  runtime       = "provided.al2023"
}

resource "aws_dynamodb_table" "orders" {
  name     = "orders-status"
  hash_key = "id"
}

resource "aws_iam_role" "lambda" {
  name = "orders-workflow-lambda"
}

resource "aws_cloudwatch_log_group" "alarms" {
  count = var.enable_logs ? 1 : 0
  name  = "/orders/workflow"
}

variable "enable_logs" {
  default = false
}

resource "aws_sfn_state_machine" "orders" {
  name     = "orders-workflow"
  role_arn = aws_iam_role.lambda.arn
  definition = templatefile("${path.module}/workflow.asl.json", {
    validate_arn = aws_lambda_function.validate.arn
    charge_arn   = aws_lambda_function.charge.arn
    notify_arn   = aws_lambda_function.notify.arn
    table_name   = aws_dynamodb_table.orders.name
  })
}
