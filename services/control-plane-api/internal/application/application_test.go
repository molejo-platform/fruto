package application

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestOpenStoreRejectsInvalidDatabaseCAPEM(t *testing.T) {
	t.Setenv("MOLEJO_DATABASE_CA_PEM", "not-a-certificate")
	_, err := openStore(
		context.Background(),
		"postgres://molejo:molejo@database.example:5432/molejo?sslmode=verify-full",
	)
	if err == nil || !strings.Contains(err.Error(), "contains no certificates") {
		t.Fatalf("error = %v", err)
	}
}

func TestReadAgentTLSMaterialSupportsFileOrInjectedPEM(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(path, []byte("from-file"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("TEST_AGENT_TLS_FILE", path)
	material, configured, err := readAgentTLSMaterial("TEST_AGENT_TLS_FILE", "TEST_AGENT_TLS_PEM", "test material")
	if err != nil || !configured || string(material) != "from-file" {
		t.Fatalf("file material configured=%t err=%v value=%q", configured, err, material)
	}

	t.Setenv("TEST_AGENT_TLS_FILE", "")
	t.Setenv("TEST_AGENT_TLS_PEM", "from-environment")
	material, configured, err = readAgentTLSMaterial("TEST_AGENT_TLS_FILE", "TEST_AGENT_TLS_PEM", "test material")
	if err != nil || !configured || string(material) != "from-environment" {
		t.Fatalf("environment material configured=%t err=%v value=%q", configured, err, material)
	}
}

func TestReadAgentTLSMaterialRejectsAmbiguousSource(t *testing.T) {
	t.Setenv("TEST_AGENT_TLS_FILE", filepath.Join(t.TempDir(), "ca.pem"))
	t.Setenv("TEST_AGENT_TLS_PEM", "from-environment")
	_, _, err := readAgentTLSMaterial("TEST_AGENT_TLS_FILE", "TEST_AGENT_TLS_PEM", "test material")
	if err == nil || !strings.Contains(err.Error(), "both file and PEM value") {
		t.Fatalf("error = %v", err)
	}
}

func TestAgentGRPCShutdownDoesNotWaitForStalledHandshake(t *testing.T) {
	baseListener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener := &handshakeListener{Listener: baseListener, readStarted: make(chan struct{})}
	server := newAgentGRPCServer(20 * time.Millisecond)
	serveDone := make(chan struct{})
	go func() {
		_ = server.Serve(listener)
		close(serveDone)
	}()

	connection, err := net.Dial("tcp", listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	<-listener.readStarted

	started := time.Now()
	gracefulStopGRPC(server, 20*time.Millisecond)
	if elapsed := time.Since(started); elapsed > time.Second {
		t.Fatalf("bounded gRPC stop took %s", elapsed)
	}
	select {
	case <-serveDone:
	case <-time.After(time.Second):
		t.Fatal("gRPC Serve did not stop")
	}
}

type handshakeListener struct {
	net.Listener
	readStarted chan struct{}
}

func (l *handshakeListener) Accept() (net.Conn, error) {
	connection, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &readSignalConnection{Conn: connection, readStarted: l.readStarted}, nil
}

type readSignalConnection struct {
	net.Conn
	readStarted chan struct{}
	once        sync.Once
}

func (c *readSignalConnection) Read(buffer []byte) (int, error) {
	c.once.Do(func() { close(c.readStarted) })
	return c.Conn.Read(buffer)
}

func TestBootstrapWorkspaceUsesItsPublicIDAsNamespace(t *testing.T) {
	workspaceID := "ws-abcdefghijklmnopqrst"
	workspace := bootstrapWorkspace(workspaceID)

	if workspace.PublicID != workspaceID || workspace.Namespace != workspaceID {
		t.Fatalf("bootstrap workspace = %+v", workspace)
	}
}
