// A static, dependency-free fixture serves the immutable marker baked into its OCI layer.
package main

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"time"
)

func main() {
	if len(os.Args) == 4 && os.Args[1] == "check" {
		client := &http.Client{Timeout: 10 * time.Second}
		response, err := client.Get(os.Args[2])
		if err != nil {
			os.Exit(1)
		}
		defer response.Body.Close()
		body, err := io.ReadAll(io.LimitReader(response.Body, 1024))
		if err != nil || response.StatusCode != 200 || string(body) != os.Args[3] {
			os.Exit(1)
		}
		fmt.Println("fixture-response-verified")
		return
	}
	marker, err := os.ReadFile("/lab-marker")
	if err != nil {
		os.Exit(1)
	}
	server := &http.Server{Addr: ":8080", ReadHeaderTimeout: 5 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = w.Write(marker) })}
	if server.ListenAndServe() != nil {
		os.Exit(1)
	}
}
