package com.acme.orders.service;

@Service
@RequiredArgsConstructor
public class OrderServiceImpl implements OrderService {

    private final OrderRepository orderRepository;
    private final InventoryClient inventoryClient;
    private final OrderEventPublisher eventPublisher;
    private final PricingClient pricingClient;

    @Override
    public List<OrderDto> findAll(String status) {
        return orderRepository.findByStatus(status).stream().map(this::toDto).toList();
    }

    @Override
    public OrderDto findById(Long id) {
        return toDto(orderRepository.findById(id).orElseThrow());
    }

    @Override
    @Transactional
    public OrderDto create(CreateOrderRequest request) {
        validateStock(request);
        pricingClient.priceFor(request.items().get(0).sku());
        Order saved = orderRepository.save(new Order(request));
        eventPublisher.publishCreated(saved);
        return toDto(saved);
    }

    @Override
    public void cancel(Long id) {
        Order o = orderRepository.findById(id).orElseThrow();
        o.setStatus("CANCELLED");
        orderRepository.save(o);
        eventPublisher.publishCancelled(o);
    }

    private void validateStock(CreateOrderRequest request) {
        for (var item : request.items()) {
            if (!inventoryClient.checkStock(item.sku(), item.qty())) {
                throw new IllegalStateException("Out of stock: " + item.sku());
            }
        }
    }

    private OrderDto toDto(Order o) { return new OrderDto(o); }
}
