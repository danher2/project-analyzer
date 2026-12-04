locals {
  full_name = "${var.name}-${var.environment}"
  port      = 8080
}

resource "aws_ecs_cluster" "main" {
  name = local.full_name
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/${local.full_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "task" {
  name               = "${local.full_name}-task"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_ecs_task_definition" "app" {
  family             = local.full_name
  execution_role_arn = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name  = var.name
    image = var.image
    portMappings = [{ containerPort = local.port }]
    environment = [
      { name = "SPRING_PROFILES_ACTIVE", value = var.environment },
      { name = "DB_HOST", value = var.db_host },
      { name = "ORDERS_QUEUE_URL", value = aws_sqs_queue.orders.url }
    ]
    logConfiguration = { options = { "awslogs-group" = aws_cloudwatch_log_group.app.name } }
  }])
}

resource "aws_lb" "app" {
  name               = local.full_name
  load_balancer_type = "application"
  subnets            = var.public_subnet_ids
}

resource "aws_lb_target_group" "app" {
  port        = local.port
  protocol    = "HTTP"
  vpc_id      = var.vpc_id
  target_type = "ip"
  health_check {
    path = "/orders/actuator/health"
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.app.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
}

resource "aws_ecs_service" "app" {
  name            = local.full_name
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.app.arn
  desired_count   = var.desired_count
  network_configuration {
    subnets = var.private_subnet_ids
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = var.name
    container_port   = local.port
  }
  depends_on = [aws_lb_listener.https]
}

resource "aws_sqs_queue" "orders" {
  name = "${local.full_name}-orders"
}

resource "aws_route53_record" "app" {
  zone_id = var.zone_id
  name    = var.domain
  type    = "A"
  alias {
    name    = aws_lb.app.dns_name
    zone_id = aws_lb.app.zone_id
    evaluate_target_health = true
  }
}
