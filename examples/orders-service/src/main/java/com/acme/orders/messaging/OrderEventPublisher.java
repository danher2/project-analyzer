package com.acme.orders.messaging;
@Component
public class OrderEventPublisher {
    private final KafkaTemplate<String, Object> kafkaTemplate;
    @Value("${app.kafka.topics.order-events}")
    private String topic;
    public OrderEventPublisher(KafkaTemplate<String, Object> kafkaTemplate) { this.kafkaTemplate = kafkaTemplate; }
    public void publishCreated(Order o) { kafkaTemplate.send(topic, o); }
    public void publishCancelled(Order o) { kafkaTemplate.send("order-cancelled", o); }
}
