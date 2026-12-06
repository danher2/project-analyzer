package main

import (
	"github.acme.internal/payments-go/internal/handler"
	"github.com/gin-gonic/gin"
)

func main() {
	r := gin.Default()
	r.GET("/health", func(c *gin.Context) { c.String(200, "ok") })
	api := r.Group("/api")
	v1 := api.Group("/v1")
	h := handler.New(nil)
	v1.POST("/payments", h.CreatePayment)
	v1.GET("/payments/:id", h.GetPayment)
	v1.GET("/customers/:id/summary", h.Summary)
	h.RegisterAdmin(v1.Group("/admin"))
	r.Run(":8090")
}
