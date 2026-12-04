terraform {
  backend "s3" {}
}

locals {
  alarm_threshold = {
    review = 50
    test   = 20
    prod   = 5
  }[terraform.workspace]
}

resource "aws_sns_topic" "alerts" {
  name = "orders-alerts-${terraform.workspace}"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name          = "orders-5xx-${terraform.workspace}"
  threshold           = local.alarm_threshold
  alarm_actions       = [aws_sns_topic.alerts.arn]
  metric_name         = "HTTPCode_Target_5XX_Count"
  namespace           = "AWS/ApplicationELB"
}

resource "aws_apigatewayv2_api" "status" {
  name          = "orders-status"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_route" "status" {
  api_id    = aws_apigatewayv2_api.status.id
  route_key = "GET /status"
  target    = "integrations/${aws_apigatewayv2_integration.status.id}"
}

resource "aws_apigatewayv2_integration" "status" {
  api_id           = aws_apigatewayv2_api.status.id
  integration_type = "HTTP_PROXY"
  integration_uri  = var.status_url
}
