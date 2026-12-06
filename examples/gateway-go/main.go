package main

import (
	"net/http"

	"github.com/go-chi/chi/v5"
	"github.com/gorilla/mux"
)

func main() {
	r := chi.NewRouter()
	r.Get("/", index)
	r.Route("/users", func(r chi.Router) {
		r.Get("/", listUsers)
		r.Route("/{id}", func(r chi.Router) {
			r.Get("/", getUser)
			r.Delete("/", deleteUser)
		})
	})
	r.Mount("/legacy", legacyRouter())

	mux := http.NewServeMux()
	mux.HandleFunc("GET /v2/items/{id}", getItem)
	mux.HandleFunc("/v2/ping", ping)
	http.ListenAndServe(":8080", r)
}

func legacyRouter() http.Handler {
	m := mux.NewRouter()
	s := m.PathPrefix("/api").Subrouter()
	s.HandleFunc("/orders", legacyOrders).Methods("GET", "POST")
	return m
}

func index(w http.ResponseWriter, r *http.Request) {}
func listUsers(w http.ResponseWriter, r *http.Request) {
	resp, _ := http.Get("https://users.acme.internal/v1/users")
	_ = resp
}
func getUser(w http.ResponseWriter, r *http.Request)      {}
func deleteUser(w http.ResponseWriter, r *http.Request)   {}
func getItem(w http.ResponseWriter, r *http.Request)      {}
func ping(w http.ResponseWriter, r *http.Request)         {}
func legacyOrders(w http.ResponseWriter, r *http.Request) {}
