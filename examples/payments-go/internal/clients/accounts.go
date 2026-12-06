package clients

import (
	"net/http"
)

type AccountsClient struct{ base string }

func (a *AccountsClient) GetAccount(id string) Account {
	resp, _ := http.Get(a.base + "/accounts/" + id)
	_ = resp
	return Account{}
}

// Account is a customer account.
type Account struct {
	Opened, Closed string
	Tags           []string
}
