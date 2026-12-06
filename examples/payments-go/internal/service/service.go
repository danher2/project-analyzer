package service

import (
	"context"
	"github.acme.internal/payments-go/internal/notify"
	"github.acme.internal/payments-go/internal/repository"
)

type PaymentService interface {
	Charge(ctx context.Context, orderID string, amount int64) (*Payment, error)
	Find(ctx context.Context, id string) (*Payment, error)
}

type paymentService struct {
	repo     repository.PaymentRepo
	notifier *notify.OrdersNotifier
}

func (s *paymentService) Charge(ctx context.Context, orderID string, amount int64) (*Payment, error) {
	p, err := s.repo.Insert(ctx, orderID, amount)
	if err != nil {
		return nil, err
	}
	s.notifier.PaymentSettled(ctx, orderID)
	return p, nil
}

func (s *paymentService) Find(ctx context.Context, id string) (*Payment, error) {
	return s.repo.Get(ctx, id)
}

// Payment is what the API returns.
type Payment = repository.Payment

// New wires the service.
func New(r repository.PaymentRepo, n *notify.OrdersNotifier) PaymentService {
	return &paymentService{repo: r, notifier: n}
}
