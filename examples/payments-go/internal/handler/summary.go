package handler

import (
	"github.acme.internal/payments-go/internal/clients"
	"github.acme.internal/payments-go/internal/service"
	"github.com/gin-gonic/gin"
	"golang.org/x/sync/errgroup"
	"math"
)

// Summary computes a payment summary for a customer.
func (h *PaymentHandler) Summary(c *gin.Context) {
	id := c.Param("id")
	// the summary and the payment list are loaded at the same time
	g, _ := errgroup.WithContext(c)
	var s float64
	var last *service.Payment
	g.Go(func() error { s = calculations(id); return nil })
	g.Go(func() error { var err error; last, err = h.svc.Find(c, id); return err })
	if err := g.Wait(); err != nil {
		c.JSON(500, err)
		return
	}
	c.JSON(200, gin.H{"total": s, "last": last})
}

func calculations(customerID string) float64 {
	acct := fetchAccountDetails(customerID)
	total := 0.0
	if isAfter(acct.Opened, "2020-01-01") && containsString(acct.Tags, "vip") {
		total = roundFloat(float64(monthDiff(acct.Opened, "2026-12-01")) * 1.5)
	}
	if monthDifference(acct.Opened, acct.Closed) > 12 {
		total = roundFloat(total * 0.9)
	}
	return total
}

func fetchAccountDetails(id string) clients.Account { return accountsClient.GetAccount(id) }

func roundFloat(v float64) float64    { return math.Round(v*100) / 100 }
func isAfter(a, b string) bool        { return a > b }
func monthDiff(a, b string) int       { return monthDifference(a, b) }
func monthDifference(a, b string) int { return len(a) - len(b) }
func containsString(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}

var accountsClient = &clients.AccountsClient{}
