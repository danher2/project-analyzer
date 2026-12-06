package notify

import (
	"context"
	"fmt"
	"net/http"
)

type OrdersNotifier struct {
	baseURL string
	client  *http.Client
}

func (n *OrdersNotifier) PaymentSettled(ctx context.Context, orderID string) error {
	return n.post(ctx, "/api/v1/orders/"+orderID+"/paid")
}

func (n *OrdersNotifier) PaymentFailed(ctx context.Context, orderID string) error {
	return n.post(ctx, fmt.Sprintf("/api/v1/orders/%s/failed", orderID))
}

func (n *OrdersNotifier) post(ctx context.Context, path string) error {
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, n.baseURL+path, nil)
	_, err := n.client.Do(req)
	return err
}
