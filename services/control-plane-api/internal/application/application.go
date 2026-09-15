package application

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	awsconfig "github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"

	clusteragentv1alpha1 "github.com/molejo-platform/molejo/contracts/molejo/clusteragent/v1alpha1"
	"github.com/molejo-platform/molejo/packages/capabilitycontract"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/api"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/auth"
	controlbuild "github.com/molejo-platform/molejo/services/control-plane-api/internal/build"
	controlagent "github.com/molejo-platform/molejo/services/control-plane-api/internal/clusteragent"
	controldelivery "github.com/molejo-platform/molejo/services/control-plane-api/internal/delivery"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/domain"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/githubapp"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/historicalmetrics"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/observability"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/operationworker"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/parameters"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/providerbinding"
	"github.com/molejo-platform/molejo/services/control-plane-api/internal/store"
)

const agentGRPCShutdownTimeout = 5 * time.Second

// Run dispatches and executes one control-plane process mode.
func Run(version string, args []string) error {
	command := "serve"
	if len(args) > 1 {
		command = args[1]
	}
	slog.Info("control plane starting", "version", version, "command", command)
	switch command {
	case "hash-password":
		return hashPassword()
	case "migrate":
		return withStore(func(s *store.Store) error { return s.Migrate(context.Background()) })
	case "bootstrap":
		return bootstrap()
	case "build-worker":
		return runBuildWorker()
	case "delivery-worker":
		return runDeliveryWorker()
	case "parameter-worker":
		return runParameterWorker()
	}
	if command != "serve" {
		return fmt.Errorf("unknown command %q", command)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	s, err := openStore(ctx, env("MOLEJO_DATABASE_URL", "postgres://molejo:molejo@127.0.0.1:5432/molejo"))
	if err != nil {
		return err
	}
	defer s.Close()
	if os.Getenv("MOLEJO_AUTO_MIGRATE") == "true" {
		if err = s.Migrate(ctx); err != nil {
			return err
		}
	}
	if err = configureStorageProfile(ctx, s); err != nil {
		return err
	}
	cfg, err := loadHTTPConfig()
	if err != nil {
		return err
	}
	s.SetPublicationPolicy(store.NewPublicationPolicy(cfg.PublicDomain, cfg.PublicStatefulDomain, cfg.PublicTCPEnabled, cfg.PublicTCPMinimumPort, cfg.PublicTCPMaximumPort))
	historicalObservability, err := historicalObservabilityReaders()
	if err != nil {
		return err
	}
	parameterSecrets, secretFingerprintKey, err := parameterSecretStore()
	if err != nil {
		return err
	}
	github, err := githubService(cfg)
	if err != nil {
		return err
	}
	githubWebhookSecret, err := readOptionalSecretFile("GITHUB_WEBHOOK_SECRET_FILE")
	if err != nil {
		return err
	}
	passwordResetKey, err := readOptionalSecretFile("MOLEJO_PASSWORD_RESET_KEY_FILE")
	if err != nil {
		return err
	}
	if err = operationworker.ValidateTiming(cfg.OperationLease, operationworker.DefaultCommandTimeout); err != nil {
		return fmt.Errorf("invalid runtime command timing: %w", err)
	}
	dispatcher := &operationworker.Worker{
		Store: s, Publication: s.PublicationPolicy(), ParameterSecrets: parameterSecrets,
		OperationLease: cfg.OperationLease, CommandTimeout: operationworker.DefaultCommandTimeout, Logger: slog.Default(),
	}
	runtimeQueryBroker := controlagent.NewRuntimeQueryBroker(s)
	agentSigner, agentServerCAPEM, agentTrustBundleID, grpcServer, grpcListener, err := configureAgentPairing(s, dispatcher, runtimeQueryBroker)
	if err != nil {
		return err
	}
	currentObservability := controlagent.NewRuntimeObservability(runtimeQueryBroker)
	historicalMetricBindings := historicalmetrics.NewService(s, &http.Client{Timeout: 12 * time.Second})
	server := api.NewServer(cfg, api.Dependencies{
		Store:                    s,
		Logger:                   slog.Default(),
		GitHub:                   github,
		GitHubWebhookSecret:      githubWebhookSecret,
		ParameterSecrets:         parameterSecrets,
		SecretFingerprintKey:     secretFingerprintKey,
		PasswordResetKey:         passwordResetKey,
		AuthenticationSecrets:    parameterSecrets,
		HistoricalLogs:           historicalObservability.logs,
		HistoricalMetrics:        historicalMetricBindings,
		HistoricalMetricBindings: historicalMetricBindings,
		HistoricalEvents:         historicalObservability.events,
		CurrentLogs:              currentObservability,
		CurrentMetrics:           currentObservability,
		CurrentEvents:            currentObservability,
		ProviderInventory:        configuredProviderInventory(github, parameterSecrets),
		AgentSigner:              agentSigner,
		AgentServerCAPEM:         agentServerCAPEM,
		AgentTrustBundleID:       agentTrustBundleID,
	})
	httpServer := &http.Server{Addr: env("MOLEJO_HTTP_ADDR", ":8080"), Handler: server.Handler(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 20 * time.Second, WriteTimeout: 20 * time.Second, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 16 << 10}
	httpTLSCertificate := strings.TrimSpace(os.Getenv("MOLEJO_HTTP_TLS_CERT_FILE"))
	httpTLSKey := strings.TrimSpace(os.Getenv("MOLEJO_HTTP_TLS_KEY_FILE"))
	if (httpTLSCertificate == "") != (httpTLSKey == "") {
		return fmt.Errorf("HTTP TLS configuration is incomplete")
	}
	if httpTLSCertificate != "" {
		httpServer.TLSConfig = &tls.Config{MinVersion: tls.VersionTLS13}
	}
	httpErrors := make(chan error, 1)
	go func() {
		if httpTLSCertificate != "" {
			httpErrors <- httpServer.ListenAndServeTLS(httpTLSCertificate, httpTLSKey)
			return
		}
		httpErrors <- httpServer.ListenAndServe()
	}()
	grpcErrors := make(chan error, 1)
	if grpcServer != nil {
		go func() { grpcErrors <- grpcServer.Serve(grpcListener) }()
		slog.Info("control plane Agent gRPC listening", "address", grpcListener.Addr().String())
	}
	slog.Info("control plane listening", "address", httpServer.Addr)
	var serveErr error
	select {
	case <-ctx.Done():
	case serveErr = <-httpErrors:
		if errors.Is(serveErr, http.ErrServerClosed) {
			serveErr = nil
		}
	case serveErr = <-grpcErrors:
	}
	shutdown, stop := context.WithTimeout(context.Background(), 5*time.Second)
	defer stop()
	_ = httpServer.Shutdown(shutdown)
	if grpcServer != nil {
		gracefulStopGRPC(grpcServer, agentGRPCShutdownTimeout)
	}
	return serveErr
}

func newAgentGRPCServer(connectionTimeout time.Duration, options ...grpc.ServerOption) *grpc.Server {
	return grpc.NewServer(append(options, grpc.ConnectionTimeout(connectionTimeout))...)
}

func configuredProviderInventory(github githubapp.Service, secretStore parameters.SecretValueStore) providerbinding.Inventory {
	bindings := make([]providerbinding.Binding, 0, 6)
	configured := func(id capabilitycontract.ID) {
		bindings = append(bindings, providerbinding.Binding{Capability: id, Configured: true, Health: providerbinding.HealthUnknown})
	}
	if github != nil {
		configured(capabilitycontract.SourceGitHub)
	}
	if strings.TrimSpace(os.Getenv("MOLEJO_BUILDKIT_ADDRESS")) != "" && strings.TrimSpace(os.Getenv("MOLEJO_BUILD_IMAGE_REPOSITORY")) != "" {
		configured(capabilitycontract.BuildManaged)
	}
	if _, unavailable := secretStore.(parameters.UnavailableStore); !unavailable {
		configured(capabilitycontract.ParametersSecretStatic)
	}
	if strings.TrimSpace(os.Getenv("MOLEJO_CLICKHOUSE_URL")) != "" {
		configured(capabilitycontract.TelemetryLogsHistorical)
		configured(capabilitycontract.TelemetryEventsHistorical)
	}
	return providerbinding.New(bindings...)
}

func gracefulStopGRPC(server *grpc.Server, timeout time.Duration) {
	done := make(chan struct{})
	go func() {
		server.GracefulStop()
		close(done)
	}()
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		server.Stop()
		<-done
	}
}

func configureAgentPairing(registry *store.Store, dispatcher controlagent.RuntimeDispatcher, runtimeQueries *controlagent.RuntimeQueryBroker) (api.AgentCertificateSigner, []byte, string, *grpc.Server, net.Listener, error) {
	caCertificatePEM, caCertificateProvided, err := readAgentTLSMaterial("MOLEJO_AGENT_CA_CERT_FILE", "MOLEJO_AGENT_CA_CERT_PEM", "Agent CA certificate")
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	caKeyPEM, caKeyProvided, err := readAgentTLSMaterial("MOLEJO_AGENT_CA_KEY_FILE", "MOLEJO_AGENT_CA_KEY_PEM", "Agent CA key")
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	serverCertificatePEM, serverCertificateProvided, err := readAgentTLSMaterial("MOLEJO_AGENT_SERVER_CERT_FILE", "MOLEJO_AGENT_SERVER_CERT_PEM", "Agent gRPC server certificate")
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	serverKeyPEM, serverKeyProvided, err := readAgentTLSMaterial("MOLEJO_AGENT_SERVER_KEY_FILE", "MOLEJO_AGENT_SERVER_KEY_PEM", "Agent gRPC server key")
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	configured := []bool{caCertificateProvided, caKeyProvided, serverCertificateProvided, serverKeyProvided}
	provided := 0
	for _, value := range configured {
		if value {
			provided++
		}
	}
	if provided == 0 {
		return nil, nil, "", nil, nil, nil
	}
	if provided != len(configured) {
		return nil, nil, "", nil, nil, fmt.Errorf("Agent pairing TLS configuration is incomplete")
	}
	validity, err := durationEnv("MOLEJO_AGENT_CERTIFICATE_TTL", 7*24*time.Hour)
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	signer, err := controlagent.NewSigner(caCertificatePEM, caKeyPEM, validity)
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	serverCertificate, err := tls.X509KeyPair(serverCertificatePEM, serverKeyPEM)
	if err != nil {
		return nil, nil, "", nil, nil, fmt.Errorf("load Agent gRPC server identity: %w", err)
	}
	clientRoots := x509.NewCertPool()
	if !clientRoots.AppendCertsFromPEM(caCertificatePEM) {
		return nil, nil, "", nil, nil, fmt.Errorf("Agent CA certificate is invalid")
	}
	serverCAPEM := caCertificatePEM
	if material, configured, readErr := readAgentTLSMaterial("MOLEJO_AGENT_SERVER_CA_CERT_FILE", "MOLEJO_AGENT_SERVER_CA_CERT_PEM", "Agent server CA certificate"); readErr != nil {
		return nil, nil, "", nil, nil, readErr
	} else if configured {
		serverCAPEM = material
		serverRoots := x509.NewCertPool()
		if !serverRoots.AppendCertsFromPEM(serverCAPEM) {
			return nil, nil, "", nil, nil, fmt.Errorf("Agent server CA certificate is invalid")
		}
	}
	trustBundleID, err := controlagent.TrustBundleID(signer.AuthorityID(), serverCAPEM)
	if err != nil {
		return nil, nil, "", nil, nil, err
	}
	listener, err := net.Listen("tcp", env("MOLEJO_AGENT_GRPC_ADDR", ":8443"))
	if err != nil {
		return nil, nil, "", nil, nil, fmt.Errorf("listen for Agent gRPC: %w", err)
	}
	grpcServer := newAgentGRPCServer(agentGRPCShutdownTimeout, grpc.Creds(credentials.NewTLS(&tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{serverCertificate}, ClientAuth: tls.RequireAndVerifyClientCert, ClientCAs: clientRoots})))
	service := controlagent.NewGRPCService(registry, dispatcher, 5*time.Second)
	service.ConfigureCertificateRenewal(signer, serverCAPEM, trustBundleID)
	service.ConfigureRuntimeQueries(runtimeQueries)
	clusteragentv1alpha1.RegisterClusterAgentServiceServer(grpcServer, service)
	return signer, serverCAPEM, trustBundleID, grpcServer, listener, nil
}

func readAgentTLSMaterial(fileVariable, pemVariable, description string) ([]byte, bool, error) {
	path := strings.TrimSpace(os.Getenv(fileVariable))
	value := os.Getenv(pemVariable)
	if path != "" && strings.TrimSpace(value) != "" {
		return nil, false, fmt.Errorf("%s is configured by both file and PEM value", description)
	}
	if path != "" {
		material, err := os.ReadFile(path)
		if err != nil {
			return nil, false, fmt.Errorf("read %s: %w", description, err)
		}
		return material, true, nil
	}
	if strings.TrimSpace(value) != "" {
		return []byte(value), true, nil
	}
	return nil, false, nil
}

func runParameterWorker() error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	databaseURL := strings.TrimSpace(os.Getenv("MOLEJO_DATABASE_URL"))
	if databaseURL == "" {
		return fmt.Errorf("MOLEJO_DATABASE_URL is required")
	}
	s, err := openStore(ctx, databaseURL)
	if err != nil {
		return err
	}
	defer s.Close()
	if err = s.SchemaReady(ctx); err != nil {
		return fmt.Errorf("parameter schema is not ready: %w", err)
	}
	backend, err := openBaoStore()
	if err != nil {
		return err
	}
	cfg := api.DefaultConfig()
	if cfg.ParameterRetention, err = durationEnv("MOLEJO_PARAMETER_RETENTION", cfg.ParameterRetention); err != nil {
		return err
	}
	if cfg.ParameterMutationTimeout, err = durationEnv("MOLEJO_PARAMETER_MUTATION_TIMEOUT", cfg.ParameterMutationTimeout); err != nil {
		return err
	}
	worker := parameters.Worker{
		Store:           s,
		Secrets:         backend,
		MutationTimeout: cfg.ParameterMutationTimeout,
		Logger:          slog.Default(),
	}
	worker.Run(ctx)
	return nil
}

func runDeliveryWorker() error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	databaseURL := strings.TrimSpace(os.Getenv("MOLEJO_DATABASE_URL"))
	if databaseURL == "" {
		return fmt.Errorf("MOLEJO_DATABASE_URL is required")
	}
	s, err := openStore(ctx, databaseURL)
	if err != nil {
		return err
	}
	defer s.Close()
	if err = s.SchemaReady(ctx); err != nil {
		return fmt.Errorf("delivery schema is not ready: %w", err)
	}
	github, err := githubBuildService(15 * time.Second)
	if err != nil {
		return err
	}
	lease, err := durationEnv("MOLEJO_DELIVERY_LEASE", time.Minute)
	if err != nil {
		return err
	}
	worker := controldelivery.Worker{Store: s, GitHub: github, Lease: lease}
	worker.Run(ctx, env("MOLEJO_DELIVERY_WORKER_ID", "delivery-worker-1"))
	return nil
}

func parameterSecretStore() (parameters.SecretValueStore, []byte, error) {
	table := strings.TrimSpace(os.Getenv("MOLEJO_PARAMETER_DYNAMODB_TABLE"))
	if table != "" && strings.TrimSpace(os.Getenv("MOLEJO_OPENBAO_ADDR")) != "" {
		return nil, nil, fmt.Errorf("configure only one parameter secret backend")
	}
	backend, err := openBaoStore()
	if err != nil {
		return nil, nil, err
	}
	if table != "" {
		config, loadErr := awsconfig.LoadDefaultConfig(context.Background())
		if loadErr != nil {
			return nil, nil, fmt.Errorf("load AWS configuration: %w", loadErr)
		}
		backend, err = parameters.NewDynamoDB(table, dynamodb.NewFromConfig(config))
		if err != nil {
			return nil, nil, err
		}
	}
	if _, unavailable := backend.(parameters.UnavailableStore); unavailable {
		return backend, nil, nil
	}
	fingerprintKey, err := readSecretFileOrEnv(
		"MOLEJO_PARAMETER_FINGERPRINT_KEY_FILE", "MOLEJO_PARAMETER_FINGERPRINT_KEY",
	)
	if err != nil {
		return nil, nil, err
	}
	if len(fingerprintKey) < 32 {
		return nil, nil, fmt.Errorf("MOLEJO_PARAMETER_FINGERPRINT_KEY_FILE must contain at least 32 bytes")
	}
	return backend, []byte(fingerprintKey), nil
}

func readSecretFileOrEnv(fileEnv, valueEnv string) (string, error) {
	if value := os.Getenv(valueEnv); value != "" {
		return value, nil
	}
	return readSecretFile(fileEnv)
}

func openBaoStore() (parameters.SecretValueStore, error) {
	address := strings.TrimSpace(os.Getenv("MOLEJO_OPENBAO_ADDR"))
	if address == "" {
		return parameters.UnavailableStore{}, nil
	}
	caPath := strings.TrimSpace(os.Getenv("MOLEJO_OPENBAO_CA_FILE"))
	if caPath == "" {
		return nil, fmt.Errorf("MOLEJO_OPENBAO_CA_FILE is required")
	}
	caPEM, err := os.ReadFile(caPath)
	if err != nil {
		return nil, fmt.Errorf("read OpenBao CA: %w", err)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("OpenBao CA is invalid")
	}
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: roots}}}
	backend, err := parameters.NewOpenBaoKV2(parameters.OpenBaoConfig{
		Address:                 address,
		KubernetesAuthMount:     env("MOLEJO_OPENBAO_KUBERNETES_AUTH_MOUNT", "kubernetes"),
		KubernetesRole:          env("MOLEJO_OPENBAO_ROLE", "molejo-control-plane"),
		ServiceAccountTokenFile: env("MOLEJO_OPENBAO_SERVICE_ACCOUNT_TOKEN_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/token"),
		Mount:                   env("MOLEJO_OPENBAO_KV_MOUNT", "parameters"),
		HTTPClient:              client,
	})
	if err != nil {
		return nil, err
	}
	return backend, nil
}

func runBuildWorker() error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	databaseURL := strings.TrimSpace(os.Getenv("MOLEJO_DATABASE_URL"))
	if databaseURL == "" {
		return fmt.Errorf("MOLEJO_DATABASE_URL is required")
	}
	s, err := openStore(ctx, databaseURL)
	if err != nil {
		return err
	}
	defer s.Close()
	if err = s.SchemaReady(ctx); err != nil {
		return fmt.Errorf("build schema is not ready: %w", err)
	}
	buildTimeout, err := durationEnv("MOLEJO_BUILD_TIMEOUT", 10*time.Minute)
	if err != nil {
		return err
	}
	github, err := githubBuildService(buildTimeout)
	if err != nil {
		return err
	}
	buildLease, err := durationEnv("MOLEJO_BUILD_LEASE", buildTimeout+time.Minute)
	if err != nil {
		return err
	}
	if buildLease <= buildTimeout {
		return fmt.Errorf("MOLEJO_BUILD_LEASE must be greater than MOLEJO_BUILD_TIMEOUT")
	}
	imageRepository := strings.TrimRight(strings.TrimSpace(os.Getenv("MOLEJO_BUILD_IMAGE_REPOSITORY")), "/")
	if imageRepository == "" {
		return fmt.Errorf("MOLEJO_BUILD_IMAGE_REPOSITORY is required")
	}
	if _, err = domain.ReleaseImageReference(imageRepository+"/app-abcdefghijklmnopqrst", "sha256:"+strings.Repeat("0", 64)); err != nil {
		return fmt.Errorf("invalid MOLEJO_BUILD_IMAGE_REPOSITORY: %w", err)
	}
	buildkitAddress := strings.TrimSpace(os.Getenv("MOLEJO_BUILDKIT_ADDRESS"))
	if buildkitAddress == "" {
		return fmt.Errorf("MOLEJO_BUILDKIT_ADDRESS is required")
	}
	buildkitCA := strings.TrimSpace(os.Getenv("MOLEJO_BUILDKIT_TLS_CA_FILE"))
	buildkitCert := strings.TrimSpace(os.Getenv("MOLEJO_BUILDKIT_TLS_CERT_FILE"))
	buildkitKey := strings.TrimSpace(os.Getenv("MOLEJO_BUILDKIT_TLS_KEY_FILE"))
	if buildkitCA == "" || buildkitCert == "" || buildkitKey == "" {
		return fmt.Errorf("MOLEJO_BUILDKIT_TLS_CA_FILE, MOLEJO_BUILDKIT_TLS_CERT_FILE, and MOLEJO_BUILDKIT_TLS_KEY_FILE are required")
	}
	worker := controlbuild.Worker{
		Queue:  s,
		Source: github,
		Builder: controlbuild.BuildKitRunner{
			Address:               buildkitAddress,
			ImageRepositoryPrefix: imageRepository,
			TLSCACert:             buildkitCA,
			TLSCert:               buildkitCert,
			TLSKey:                buildkitKey,
		},
		Lease:    buildLease,
		Timeout:  buildTimeout,
		TempRoot: strings.TrimSpace(os.Getenv("MOLEJO_BUILD_TEMP_ROOT")),
	}
	worker.Run(ctx, env("MOLEJO_BUILD_WORKER_ID", "build-worker-1"))
	return nil
}

func githubService(cfg api.Config) (githubapp.Service, error) {
	rawAppID := strings.TrimSpace(os.Getenv("GITHUB_APP_ID"))
	if rawAppID == "" {
		return nil, nil
	}
	appID, err := strconv.ParseInt(rawAppID, 10, 64)
	if err != nil || appID < 1 {
		return nil, fmt.Errorf("invalid GITHUB_APP_ID")
	}
	clientSecret, err := readSecretFile("GITHUB_APP_CLIENT_SECRET_FILE")
	if err != nil {
		return nil, err
	}
	privateKeyPath := strings.TrimSpace(os.Getenv("GITHUB_APP_PRIVATE_KEY_FILE"))
	if privateKeyPath == "" {
		return nil, fmt.Errorf("GITHUB_APP_PRIVATE_KEY_FILE is required")
	}
	privateKey, err := os.ReadFile(privateKeyPath)
	if err != nil {
		return nil, fmt.Errorf("read GitHub App private key: %w", err)
	}
	client, err := githubapp.New(githubapp.Config{
		AppID:        appID,
		Slug:         os.Getenv("GITHUB_APP_SLUG"),
		ClientID:     os.Getenv("GITHUB_APP_CLIENT_ID"),
		ClientSecret: clientSecret,
		PrivateKey:   privateKey,
		CallbackURL:  cfg.PublicURL + "/api/v1/github/callback",
	})
	if err != nil {
		return nil, fmt.Errorf("configure GitHub App: %w", err)
	}
	return client, nil
}

type historicalObservability struct {
	logs   observability.HistoricalLogReader
	events observability.HistoricalEventReader
}

func historicalObservabilityReaders() (historicalObservability, error) {
	readers := historicalObservability{}
	httpClient := &http.Client{Timeout: 12 * time.Second}
	if endpoint := strings.TrimSpace(os.Getenv("MOLEJO_CLICKHOUSE_URL")); endpoint != "" {
		password, err := readSecretFile("MOLEJO_CLICKHOUSE_PASSWORD_FILE")
		if err != nil {
			return historicalObservability{}, err
		}
		adapter, err := observability.NewClickHouseClient(endpoint, env("MOLEJO_CLICKHOUSE_DATABASE", "otel"), env("MOLEJO_CLICKHOUSE_USERNAME", "molejo_reader"), password, httpClient)
		if err != nil {
			return historicalObservability{}, fmt.Errorf("configure ClickHouse observability: %w", err)
		}
		readers.logs = adapter
		readers.events = adapter
	}
	return readers, nil
}

func githubBuildService(httpTimeout time.Duration) (githubapp.Service, error) {
	rawAppID := strings.TrimSpace(os.Getenv("GITHUB_APP_ID"))
	appID, err := strconv.ParseInt(rawAppID, 10, 64)
	if err != nil || appID < 1 {
		return nil, fmt.Errorf("invalid GITHUB_APP_ID")
	}
	privateKeyPath := strings.TrimSpace(os.Getenv("GITHUB_APP_PRIVATE_KEY_FILE"))
	if privateKeyPath == "" {
		return nil, fmt.Errorf("GITHUB_APP_PRIVATE_KEY_FILE is required")
	}
	privateKey, err := os.ReadFile(privateKeyPath)
	if err != nil {
		return nil, fmt.Errorf("read GitHub App private key: %w", err)
	}
	client, err := githubapp.New(githubapp.Config{AppID: appID, PrivateKey: privateKey, HTTPClient: &http.Client{Timeout: httpTimeout}})
	if err != nil {
		return nil, fmt.Errorf("configure GitHub App for builds: %w", err)
	}
	return client, nil
}

func readSecretFile(envName string) (string, error) {
	path := strings.TrimSpace(os.Getenv(envName))
	if path == "" {
		return "", fmt.Errorf("%s is required", envName)
	}
	value, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("read %s: %w", envName, err)
	}
	if strings.TrimSpace(string(value)) == "" {
		return "", fmt.Errorf("%s is empty", envName)
	}
	return strings.TrimSpace(string(value)), nil
}

func readOptionalSecretFile(envName string) ([]byte, error) {
	path := strings.TrimSpace(os.Getenv(envName))
	if path == "" {
		return nil, nil
	}
	value, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", envName, err)
	}
	value = []byte(strings.TrimSpace(string(value)))
	if len(value) < 32 {
		return nil, fmt.Errorf("%s must contain at least 32 bytes", envName)
	}
	return value, nil
}

func configureStorageProfile(ctx context.Context, storage *store.Store) error {
	id := env("MOLEJO_STORAGE_PROFILE_ID", "persistent-standard")
	minimum, err := int64Env("MOLEJO_STORAGE_PROFILE_MIN_GIB", 1)
	if err != nil {
		return err
	}
	maximum, err := int64Env("MOLEJO_STORAGE_PROFILE_MAX_GIB", 10)
	if err != nil {
		return err
	}
	total, err := int64Env("MOLEJO_STORAGE_PROFILE_TOTAL_GIB", maximum)
	if err != nil {
		return err
	}
	workspaceQuota, err := int64Env("MOLEJO_STORAGE_PROFILE_WORKSPACE_QUOTA_GIB", total)
	if err != nil {
		return err
	}
	profile := store.StorageProfileInstallation{
		ID: id, Name: env("MOLEJO_STORAGE_PROFILE_NAME", "Persistent storage"),
		MinimumSizeGiB: minimum, MaximumSizeGiB: maximum, TotalCapacityGiB: total, WorkspaceQuotaGiB: workspaceQuota,
		Expandable:      os.Getenv("MOLEJO_STORAGE_PROFILE_EXPANDABLE") == "true",
		Snapshots:       os.Getenv("MOLEJO_STORAGE_PROFILE_SNAPSHOTS") == "true",
		AutomaticBackup: os.Getenv("MOLEJO_STORAGE_PROFILE_AUTOMATIC_BACKUP") == "true",
		Durability:      env("MOLEJO_STORAGE_PROFILE_DURABILITY", "NodeLocal"),
		RuntimeBinding:  "", Enabled: true,
	}
	if err = storage.ConfigureStorageProfile(ctx, profile); err != nil {
		return fmt.Errorf("configure storage profile: %w", err)
	}
	return nil
}

func withStore(fn func(*store.Store) error) error {
	ctx := context.Background()
	s, err := openStore(ctx, env("MOLEJO_DATABASE_URL", "postgres://molejo:molejo@127.0.0.1:5432/molejo"))
	if err != nil {
		return err
	}
	defer s.Close()
	return fn(s)
}

func openStore(ctx context.Context, databaseURL string) (*store.Store, error) {
	databaseCAPEM := strings.TrimSpace(os.Getenv("MOLEJO_DATABASE_CA_PEM"))
	if databaseCAPEM == "" {
		return store.New(ctx, databaseURL)
	}
	roots, err := x509.SystemCertPool()
	if err != nil {
		return nil, fmt.Errorf("load system database trust roots: %w", err)
	}
	if roots == nil {
		roots = x509.NewCertPool()
	}
	if !roots.AppendCertsFromPEM([]byte(databaseCAPEM)) {
		return nil, fmt.Errorf("MOLEJO_DATABASE_CA_PEM contains no certificates")
	}
	return store.NewWithRootCAs(ctx, databaseURL, roots)
}

func hashPassword() error {
	password, err := io.ReadAll(os.Stdin)
	if err != nil {
		return err
	}
	value := strings.TrimSpace(string(password))
	if value == "" {
		return fmt.Errorf("password must be supplied on stdin")
	}
	hash, err := auth.HashPassword(value)
	if err != nil {
		return err
	}
	fmt.Println(hash)
	return nil
}

func bootstrap() error {
	return withStore(func(s *store.Store) error {
		if err := s.Migrate(context.Background()); err != nil {
			return err
		}
		workspaceID := strings.TrimSpace(os.Getenv("MOLEJO_WORKSPACE_ID"))
		if workspaceID == "" {
			var err error
			workspaceID, err = domain.NewPublicID("ws")
			if err != nil {
				return err
			}
		}
		actors := map[string]struct{ Role, PasswordHash string }{}
		if passwordPath := strings.TrimSpace(os.Getenv("MOLEJO_OWNER_PASSWORD_FILE")); passwordPath != "" {
			password, err := os.ReadFile(passwordPath)
			if err != nil {
				return fmt.Errorf("read owner password: %w", err)
			}
			value := strings.TrimSpace(string(password))
			if err = auth.ValidatePassword(value); err != nil {
				return fmt.Errorf("invalid owner password: %w", err)
			}
			hash, hashErr := auth.HashPassword(value)
			if hashErr != nil {
				return hashErr
			}
			actors["owner"] = struct{ Role, PasswordHash string }{Role: "owner", PasswordHash: hash}
		}
		for _, key := range []string{"owner", "tester-1", "tester-2"} {
			hash := strings.TrimSpace(os.Getenv("MOLEJO_" + strings.ToUpper(strings.ReplaceAll(key, "-", "_")) + "_PASSWORD_HASH"))
			if hash == "" {
				continue
			}
			role := "tester"
			if key == "owner" {
				role = "owner"
			}
			actors[key] = struct{ Role, PasswordHash string }{role, hash}
		}
		if len(actors) == 0 {
			return fmt.Errorf("configure at least one MOLEJO_*_PASSWORD_HASH")
		}
		ctx := context.Background()
		if err := s.Bootstrap(ctx, bootstrapWorkspace(workspaceID), actors); err != nil {
			return err
		}
		installationID := strings.TrimSpace(os.Getenv("MOLEJO_AGENT_INSTALLATION_ID"))
		tokenHashHex := strings.TrimSpace(os.Getenv("MOLEJO_AGENT_ENROLLMENT_TOKEN_HASH_HEX"))
		if installationID == "" && tokenHashHex == "" {
			return nil
		}
		if installationID == "" || tokenHashHex == "" {
			return fmt.Errorf("Agent bootstrap configuration is incomplete")
		}
		tokenHash, err := hex.DecodeString(tokenHashHex)
		if err != nil || len(tokenHash) != sha256.Size {
			return fmt.Errorf("Agent bootstrap token hash is invalid")
		}
		return s.EnsureBootstrapAgentInstallation(ctx, installationID, env("MOLEJO_AGENT_INSTALLATION_NAME", "Local cluster"), tokenHash, time.Now().UTC().Add(30*time.Minute))
	})
}

func bootstrapWorkspace(workspaceID string) domain.Workspace {
	return domain.Workspace{PublicID: workspaceID, Name: "Beta Workspace", Namespace: workspaceID}
}
