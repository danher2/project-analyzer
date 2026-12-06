package com.acme.orders.messaging;

import com.acme.orders.service.OrderService;
import lombok.RequiredArgsConstructor;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

@Component
@RequiredArgsConstructor
public class PaymentListener {
    private final OrderService orderService;
    @KafkaListener(topics = "${app.kafka.topics.payments}", groupId = "orders")
    public void onPayment(PaymentEvent e) { orderService.findById(e.orderId()); }

    @Scheduled(cron = "0 0 * * * *")
    public void cleanup() { orderService.cancel(0L); }
}
