package com.acme.orders.messaging;
@Component
@RequiredArgsConstructor
public class PaymentListener {
    private final OrderService orderService;
    @KafkaListener(topics = "${app.kafka.topics.payments}", groupId = "orders")
    public void onPayment(PaymentEvent e) { orderService.findById(e.orderId()); }

    @Scheduled(cron = "0 0 * * * *")
    public void cleanup() { orderService.cancel(0L); }
}
