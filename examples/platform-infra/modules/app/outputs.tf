output "url" {
  description = "Public URL of the service"
  value       = "https://${aws_route53_record.app.fqdn}"
}
output "lb_dns_name" { value = aws_lb.app.dns_name }
output "queue_url" { value = aws_sqs_queue.orders.url }
