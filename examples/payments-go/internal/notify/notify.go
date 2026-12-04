package notify

type OrdersNotifier struct{ baseURL string; client *http.Client }

func (n *OrdersNotifier) PaymentSettled(ctx context.Context, orderID string) error {
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, n.baseURL+"/api/v1/orders/"+orderID+"/paid", nil)
	_, err := n.client.Do(req)
	return err
}
