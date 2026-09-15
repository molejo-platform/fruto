package conformance

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type statefulParameter struct {
	ID             string `json:"id"`
	Version        int    `json:"version"`
	CurrentVersion int    `json:"currentVersion"`
}

type appVolume struct {
	Version int    `json:"version"`
	State   string `json:"state"`
}

type externalStatefulAction struct {
	RunID       string `json:"runId"`
	Namespace   string `json:"namespace"`
	RuntimeName string `json:"runtimeName"`
}

type externalStatefulResult struct {
	RunID                     string `json:"runId"`
	PodRecreated              bool   `json:"podRecreated"`
	UnauthorizedSourceBlocked bool   `json:"unauthorizedSourceBlocked"`
	Error                     string `json:"error,omitempty"`
}

func runStatefulJourney(run *ScenarioContext) error {
	ctx := run.Context
	client := run.Config.Client
	config := run.Config.Stateful
	if err := ensureStatefulStorageBinding(ctx, client, run.Config.Target.ClusterID); err != nil {
		return err
	}
	workspace, namespace, err := prepareWorkspace(run)
	if err != nil {
		return err
	}
	if err = run.Reporter.SetOutputs(RunOutputs{WorkspaceID: workspace.ID, Namespace: namespace}); err != nil {
		return err
	}

	suffix := resourceRunSuffix(run.Config.RunID)
	projectPath := "/api/v1/workspaces/" + workspace.ID + "/projects"
	project, err := createResource(ctx, client, projectPath, "Stateful "+suffix)
	if err != nil {
		return err
	}
	if err = registerCleanup(run, "Project", project, projectPath+"/"+project.ID); err != nil {
		return err
	}
	environmentPath := projectPath + "/" + project.ID + "/environments"
	environment, err := createResource(ctx, client, environmentPath, "Acceptance")
	if err != nil {
		return err
	}
	if err = registerCleanup(run, "Environment", environment, environmentPath+"/"+environment.ID); err != nil {
		return err
	}
	appPath := projectPath + "/" + project.ID + "/apps"
	app, err := createResource(ctx, client, appPath, "PostgreSQL "+suffix)
	if err != nil {
		return err
	}
	if err = registerCleanup(run, "App", app, appPath+"/"+app.ID); err != nil {
		return err
	}

	parameters, err := createStatefulParameters(run, workspace.ID, config)
	if err != nil {
		return err
	}
	runtimeConfig := statefulRuntimeConfiguration(run.Config.RunID, parameters)
	appEnvironmentPath := appPath + "/" + app.ID + "/environments"
	var target appEnvironment
	err = client.Post(ctx, appEnvironmentPath, map[string]any{
		"environmentId": environment.ID,
		"clusterId":     run.Config.Target.ClusterID,
		"branch":        "main",
		"workloadKind":  "Stateful",
		"volume": map[string]any{
			"storageProfileId": "persistent-standard",
			"sizeGiB":          1,
			"mountPath":        "/var/lib/postgresql/data",
		},
		"configuration": runtimeConfig,
	}, &target, nil, http.StatusCreated)
	if err != nil {
		return fmt.Errorf("create stateful AppEnvironment: %w", err)
	}
	targetPath := appEnvironmentPath + "/" + target.ID
	volumePath := targetPath + "/volume"
	var volume appVolume
	if err = client.Get(ctx, volumePath, &volume); err != nil {
		return fmt.Errorf("read stateful volume: %w", err)
	}
	if err = run.Reporter.AddResource(ResourceRecord{
		Kind: "AppVolume", ID: target.ID, RunID: run.Config.RunID, CleanupPath: volumePath,
		Headers: map[string]string{
			"If-Match": fmt.Sprint(volume.Version), "Idempotency-Key": idempotencyKey(run.Config.RunID, "volume-delete"),
		}, Required: true, State: "created",
	}); err != nil {
		return err
	}
	if err = run.Reporter.AddResource(ResourceRecord{
		Kind: "AppEnvironment", ID: target.ID, RunID: run.Config.RunID, CleanupPath: targetPath,
		Headers: map[string]string{
			"If-Match": fmt.Sprint(target.Version), "Idempotency-Key": idempotencyKey(run.Config.RunID, "withdraw"),
		}, Required: true, State: "created",
	}); err != nil {
		return err
	}
	if err = run.Reporter.SetOutputs(RunOutputs{WorkspaceID: workspace.ID, Namespace: namespace, AppEnvironmentID: target.ID}); err != nil {
		return err
	}

	releasePath := appPath + "/" + app.ID + "/releases"
	var release resource
	err = client.Post(ctx, releasePath, map[string]any{
		"artifact": map[string]any{"kind": "OCIImage", "reference": run.Config.Image},
		"source": map[string]any{
			"provider": "LocalConformance", "repository": "molejo-platform/conformance-postgres", "revision": run.Config.Revision,
		},
		"provenance": map[string]any{"producer": "molejo-conformance"},
	}, &release, map[string]string{"Idempotency-Key": idempotencyKey(run.Config.RunID, "release")}, http.StatusCreated, http.StatusOK)
	if err != nil {
		return fmt.Errorf("register stateful Release: %w", err)
	}
	var accepted struct {
		Operation operation `json:"operation"`
	}
	err = client.Post(ctx, targetPath+"/deployments", map[string]any{
		"releaseId": release.ID, "configurationVersion": target.ConfigurationVersion, "currentDeploymentId": nil,
	}, &accepted, map[string]string{
		"Idempotency-Key": idempotencyKey(run.Config.RunID, "deployment"), "If-Match": fmt.Sprint(target.Version),
	}, http.StatusAccepted)
	if err != nil {
		return fmt.Errorf("deploy stateful application: %w", err)
	}
	if err = waitOperation(ctx, client, accepted.Operation.ID); err != nil {
		return err
	}
	target, err = waitAppReady(ctx, client, targetPath)
	if err != nil {
		return err
	}
	if err = run.Reporter.UpdateResourceHeaders("AppEnvironment", target.ID, map[string]string{
		"If-Match": fmt.Sprint(target.Version), "Idempotency-Key": idempotencyKey(run.Config.RunID, "withdraw"),
	}); err != nil {
		return err
	}

	marker := resourceRunSuffix(run.Config.RunID + "-marker")
	if err = waitPostgres(ctx, config, "CREATE TABLE IF NOT EXISTS molejo_stateful_probe(marker text PRIMARY KEY); INSERT INTO molejo_stateful_probe VALUES ('"+marker+"') ON CONFLICT DO NOTHING;", false); err != nil {
		return err
	}
	if err = run.Assert("sql-write", "PostgreSQL accepted a TLS-authenticated marker write through the TCP publication"); err != nil {
		return err
	}

	external, err := requestExternalStatefulAction(ctx, run.Config.RunID, config.ExternalHookDir, namespace, "ap-"+target.ID)
	if err != nil {
		return err
	}
	output, err := runPSQL(ctx, config, "SELECT marker FROM molejo_stateful_probe WHERE marker = '"+marker+"';", true, config.Password)
	if err != nil || strings.TrimSpace(output) != marker {
		return errors.New("stateful marker was not preserved after Pod recreation")
	}
	if _, err = runPSQL(ctx, config, "SELECT 1", false, "invalid-credential"); err == nil {
		return errors.New("invalid PostgreSQL credential was accepted")
	}
	if err = run.Assert("stateful-persistence", "the marker survived Pod recreation and a new SQL connection; invalid credentials and an unauthorized source were rejected"); err != nil {
		return err
	}

	deleteHeaders := map[string]string{
		"If-Match": fmt.Sprint(target.Version), "Idempotency-Key": idempotencyKey(run.Config.RunID, "withdraw"),
	}
	var deletion operation
	if err = client.Delete(ctx, targetPath, &deletion, deleteHeaders, http.StatusAccepted); err != nil {
		return fmt.Errorf("withdraw stateful application: %w", err)
	}
	if err = waitOperation(ctx, client, deletion.ID); err != nil {
		return err
	}
	if err = run.Reporter.UpdateResource("AppEnvironment", target.ID, "deleted"); err != nil {
		return err
	}
	volume, err = waitVolumeState(ctx, client, volumePath, "Retained")
	if err != nil {
		return err
	}
	var volumeDeletion struct {
		Operation operation `json:"operation"`
	}
	err = client.Delete(ctx, volumePath, &volumeDeletion, map[string]string{
		"If-Match": fmt.Sprint(volume.Version), "Idempotency-Key": idempotencyKey(run.Config.RunID, "volume-delete"),
	}, http.StatusAccepted)
	if err != nil {
		return fmt.Errorf("delete retained stateful volume: %w", err)
	}
	if err = waitOperation(ctx, client, volumeDeletion.Operation.ID); err != nil {
		return err
	}
	if err = run.Reporter.UpdateResource("AppVolume", target.ID, "deleted"); err != nil {
		return err
	}
	if err = run.Reporter.SetOutputs(RunOutputs{
		WorkspaceID: workspace.ID, Namespace: namespace, AppEnvironmentID: target.ID,
		Stateful: &StatefulEvidence{
			Hostname: config.Hostname, Port: config.Port, MarkerPreserved: true,
			PodRecreated: external.PodRecreated, InvalidCredentialRejected: true,
			UnauthorizedSourceBlocked: external.UnauthorizedSourceBlocked, VolumeRetainedThenDeleted: true,
		},
	}); err != nil {
		return err
	}
	return run.Assert("stateful-cleanup", "application withdrawal retained the volume until its explicit deletion completed")
}

func ensureStatefulStorageBinding(ctx context.Context, client *Client, clusterID string) error {
	path := "/api/v1/admin/clusters/" + clusterID + "/bindings/storage/persistent-standard"
	var current resource
	err := client.Get(ctx, path, &current)
	headers := map[string]string{}
	var status *StatusError
	if err == nil {
		headers["If-Match"] = fmt.Sprint(current.Version)
	} else if !errors.As(err, &status) || status.Code != http.StatusNotFound {
		return fmt.Errorf("read storage binding: %w", err)
	}
	var binding resource
	if err = client.Put(ctx, path, map[string]string{"storageClassName": "local-path"}, &binding, headers, http.StatusOK, http.StatusCreated); err != nil {
		return fmt.Errorf("configure storage binding: %w", err)
	}
	return nil
}

func createStatefulParameters(run *ScenarioContext, workspaceID string, config StatefulConfig) ([]statefulParameter, error) {
	values := []struct {
		name  string
		value string
	}{{"POSTGRES_PASSWORD", config.Password}, {"POSTGRES_TLS_CERT", config.CertificatePEM}, {"POSTGRES_TLS_KEY", config.PrivateKeyPEM}}
	items := make([]statefulParameter, 0, len(values))
	for _, value := range values {
		var parameter statefulParameter
		path := "/api/v1/workspaces/" + workspaceID + "/parameters"
		err := run.Config.Client.Post(run.Context, path, map[string]string{
			"path": "/conformance/" + run.Config.RunID + "/" + strings.ToLower(value.name), "type": "Secret", "value": value.value,
		}, &parameter, map[string]string{"Idempotency-Key": idempotencyKey(run.Config.RunID, strings.ToLower(value.name))}, http.StatusCreated)
		if err != nil {
			return nil, fmt.Errorf("create %s parameter: %w", value.name, err)
		}
		if err = run.Reporter.AddResource(ResourceRecord{
			Kind: "Parameter", ID: parameter.ID, RunID: run.Config.RunID,
			CleanupPath: path + "/" + parameter.ID, Headers: map[string]string{"If-Match": fmt.Sprint(parameter.Version)},
			Required: true, State: "created",
		}); err != nil {
			return nil, err
		}
		items = append(items, parameter)
	}
	return items, nil
}

func statefulRuntimeConfiguration(runID string, parameters []statefulParameter) map[string]any {
	bindings := make([]map[string]any, 0, len(parameters))
	for index, name := range []string{"POSTGRES_PASSWORD", "POSTGRES_TLS_CERT", "POSTGRES_TLS_KEY"} {
		bindings = append(bindings, map[string]any{"name": name, "parameterId": parameters[index].ID, "parameterVersion": parameters[index].CurrentVersion})
	}
	probe := map[string]any{"type": "TCP", "portName": "postgres"}
	return map[string]any{
		"replicas": 1,
		"ports":    []map[string]any{{"name": "postgres", "containerPort": 5432, "protocol": "TCP"}},
		"resources": map[string]any{
			"requests": map[string]any{"cpuMillis": 50, "memoryMiB": 128},
			"limits":   map[string]any{"cpuMillis": 500, "memoryMiB": 512},
		},
		"probes": map[string]any{"startup": probe, "liveness": probe, "readiness": probe},
		"publicEndpoints": []map[string]any{{
			"name": "postgres", "type": "TCP", "portName": "postgres", "domainId": "stateful", "hostnameLabel": "pg-" + runID,
		}},
		"variables": []map[string]string{
			{"name": "PGDATA", "value": "/var/lib/postgresql/data/pgdata"},
			{"name": "POSTGRES_DB", "value": "molejo"},
			{"name": "POSTGRES_USER", "value": "molejo"},
			{"name": "POSTGRES_INITDB_ARGS", "value": "--auth-host=scram-sha-256"},
		},
		"parameters": bindings,
	}
}

func waitPostgres(ctx context.Context, config StatefulConfig, statement string, tuples bool) error {
	return await(ctx, time.Second, "PostgreSQL readiness", func(ctx context.Context) (bool, error) {
		_, err := runPSQL(ctx, config, statement, tuples, config.Password)
		if err != nil {
			return false, nil
		}
		return true, nil
	})
}

func runPSQL(ctx context.Context, config StatefulConfig, statement string, tuples bool, password string) (string, error) {
	args := []string{"-X", "-v", "ON_ERROR_STOP=1"}
	if tuples {
		args = append(args, "-A", "-t")
	}
	args = append(args,
		fmt.Sprintf("host=%s port=%d dbname=molejo user=molejo sslmode=verify-full sslrootcert=%s", config.Hostname, config.Port, config.CAFile),
		"-c", statement,
	)
	command := exec.CommandContext(ctx, "psql", args...)
	command.Env = append(os.Environ(), "PGPASSWORD="+password)
	output, err := command.CombinedOutput()
	if err != nil {
		return "", fmt.Errorf("PostgreSQL command failed")
	}
	return string(output), nil
}

func requestExternalStatefulAction(ctx context.Context, runID, directory, namespace, runtimeName string) (externalStatefulResult, error) {
	requestPath := filepath.Join(directory, "external-action.json")
	resultPath := filepath.Join(directory, "external-action-result.json")
	contents, err := json.Marshal(externalStatefulAction{RunID: runID, Namespace: namespace, RuntimeName: runtimeName})
	if err != nil {
		return externalStatefulResult{}, err
	}
	if err = os.WriteFile(requestPath, contents, 0o600); err != nil {
		return externalStatefulResult{}, fmt.Errorf("write external stateful action: %w", err)
	}
	var result externalStatefulResult
	err = await(ctx, time.Second, "external Pod recreation and source restriction checks", func(context.Context) (bool, error) {
		contents, readErr := os.ReadFile(resultPath)
		if errors.Is(readErr, os.ErrNotExist) {
			return false, nil
		}
		if readErr != nil {
			return false, readErr
		}
		if decodeErr := json.Unmarshal(contents, &result); decodeErr != nil {
			return false, decodeErr
		}
		return true, nil
	})
	if err != nil {
		return externalStatefulResult{}, err
	}
	if result.RunID != runID || result.Error != "" || !result.PodRecreated || !result.UnauthorizedSourceBlocked {
		return externalStatefulResult{}, fmt.Errorf("external stateful checks failed: %s", result.Error)
	}
	return result, nil
}

func waitVolumeState(ctx context.Context, client *Client, path, state string) (appVolume, error) {
	var volume appVolume
	err := await(ctx, time.Second, "stateful volume "+state, func(ctx context.Context) (bool, error) {
		if err := client.Get(ctx, path, &volume); err != nil {
			return false, retryUnavailable(err)
		}
		return volume.State == state, nil
	})
	return volume, err
}
