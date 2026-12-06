package repository

import (
	"context"
	"database/sql"
)

type PaymentRepo struct{ db *sql.DB }

func (r *PaymentRepo) Insert(ctx context.Context, orderID string, amount int64) (*Payment, error) {
	_, err := r.db.ExecContext(ctx, "INSERT INTO payments (order_id, amount) VALUES ($1, $2)", orderID, amount)
	return nil, err
}

func (r *PaymentRepo) Get(ctx context.Context, id string) (*Payment, error) {
	row := r.db.QueryRowContext(ctx, `SELECT id, amount FROM payments WHERE id = $1`, id)
	_ = row
	return nil, nil
}

// Payment is a stored payment.
type Payment struct {
	ID     string
	Amount int64
}
