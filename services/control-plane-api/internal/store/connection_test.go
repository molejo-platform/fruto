package store

import (
	"crypto/x509"
	"testing"
)

func TestPoolConfigUsesExplicitTLSRoots(t *testing.T) {
	roots := x509.NewCertPool()
	config, err := poolConfig(
		"postgres://molejo:molejo@database.example:5432/molejo?sslmode=verify-full",
		roots,
	)
	if err != nil {
		t.Fatal(err)
	}
	if config.ConnConfig.TLSConfig == nil {
		t.Fatal("TLS configuration is absent")
	}
	if config.ConnConfig.TLSConfig.RootCAs != roots {
		t.Fatal("explicit TLS roots were not preserved")
	}
}
