package handler

import (
	"github.acme.internal/payments-go/internal/service"
	"github.com/gin-gonic/gin"
)

// PaymentHandler serves the payments HTTP API.
type PaymentHandler struct {
	svc service.PaymentService
}

func New(s service.PaymentService) *PaymentHandler { return &PaymentHandler{svc: s} }

func (h *PaymentHandler) CreatePayment(c *gin.Context) {
	var req CreateReq
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(400, nil)
		return
	}
	p, _ := h.svc.Charge(c, req.OrderID, req.Amount)
	c.JSON(201, p)
}

func (h *PaymentHandler) GetPayment(c *gin.Context) {
	p, _ := h.svc.Find(c, c.Param("id"))
	c.JSON(200, p)
}

func (h *PaymentHandler) RegisterAdmin(g *gin.RouterGroup) {
	g.GET("/stats", h.Stats)
}

func (h *PaymentHandler) Stats(c *gin.Context) { c.JSON(200, map[string]interface{}{}) }

// CreateReq is the body of POST /payments.
type CreateReq struct {
	OrderID string `json:"orderId"`
	Amount  int64  `json:"amount"`
}
