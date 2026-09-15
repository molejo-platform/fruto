package conformance

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestStatefulConfigurationRequiresDisposableTargetAndPrivateInputs(t *testing.T) {
	valid := StatefulConfig{
		Hostname: "pg.example.test", Port: 30432, CAFile: "ca.pem",
		CertificatePEM: "certificate", PrivateKeyPEM: "key", Password: "password",
		ExternalHookDir: t.TempDir(),
	}
	if err := validateStatefulConfig(valid, Target{Disposable: true}); err != nil {
		t.Fatal(err)
	}
	if err := validateStatefulConfig(valid, Target{}); err == nil {
		t.Fatal("persistent target accepted stateful binding management")
	}
	valid.Password = ""
	if err := validateStatefulConfig(valid, Target{Disposable: true}); err == nil {
		t.Fatal("empty PostgreSQL password was accepted")
	}
}

func TestExternalStatefulActionUsesPrivateFileHandshake(t *testing.T) {
	directory := t.TempDir()
	go func() {
		requestPath := filepath.Join(directory, "external-action.json")
		for {
			contents, err := os.ReadFile(requestPath)
			if err == nil {
				var request externalStatefulAction
				if json.Unmarshal(contents, &request) != nil {
					return
				}
				result, _ := json.Marshal(externalStatefulResult{
					RunID: request.RunID, PodRecreated: true, UnauthorizedSourceBlocked: true,
				})
				_ = os.WriteFile(filepath.Join(directory, "external-action-result.json"), result, 0o600)
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	result, err := requestExternalStatefulAction(ctx, "run-1", directory, "workspace", "ap-target")
	if err != nil || !result.PodRecreated || !result.UnauthorizedSourceBlocked {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	info, err := os.Stat(filepath.Join(directory, "external-action.json"))
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("request mode=%v err=%v", info.Mode(), err)
	}
}

func TestStatefulRuntimeConfigurationUsesVersionedSecretBindings(t *testing.T) {
	configuration := statefulRuntimeConfiguration("run-1", []statefulParameter{
		{ID: "password", CurrentVersion: 1},
		{ID: "certificate", CurrentVersion: 2},
		{ID: "key", CurrentVersion: 3},
	})
	bindings := configuration["parameters"].([]map[string]any)
	if bindings[0]["parameterId"] != "password" || bindings[1]["parameterVersion"] != 2 || bindings[2]["name"] != "POSTGRES_TLS_KEY" {
		t.Fatalf("unexpected bindings: %+v", bindings)
	}
}
