package linuxcnc

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	pb "github.com/dougcalobrisi/linuxcnc-grpc/packages/go"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

const testToken = "0123456789abcdef0123456789abcdef"

type serverInfoOnly struct {
	pb.UnimplementedLinuxCNCServiceServer
}

func (serverInfoOnly) GetServerInfo(ctx context.Context, _ *pb.GetServerInfoRequest) (*pb.ServerInfo, error) {
	return &pb.ServerInfo{AuthRequired: true}, nil
}

// requireToken copies the server's check: 'authorization: Bearer <token>'.
func requireToken(ctx context.Context, req interface{}, _ *grpc.UnaryServerInfo, handler grpc.UnaryHandler) (interface{}, error) {
	md, _ := metadata.FromIncomingContext(ctx)
	values := md.Get("authorization")
	if len(values) != 1 || values[0] != "Bearer "+testToken {
		return nil, status.Error(codes.Unauthenticated, "missing or wrong token")
	}
	return handler(ctx, req)
}

func startTokenServer(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(grpc.UnaryInterceptor(requireToken))
	pb.RegisterLinuxCNCServiceServer(server, serverInfoOnly{})
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	return listener.Addr().String()
}

func getServerInfo(t *testing.T, address string, opts []grpc.DialOption) (*pb.ServerInfo, error) {
	t.Helper()
	client, err := NewClient(address, opts...)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return client.LinuxCNC.GetServerInfo(ctx, &pb.GetServerInfoRequest{})
}

func TestDialOptionsSendTheToken(t *testing.T) {
	address := startTokenServer(t)
	opts, err := DialOptions(testToken, false, "")
	if err != nil {
		t.Fatal(err)
	}
	info, err := getServerInfo(t, address, opts)
	if err != nil {
		t.Fatalf("call with the token failed: %v", err)
	}
	if !info.AuthRequired {
		t.Fatal("expected auth_required")
	}
}

func TestACallWithoutTheTokenIsRefused(t *testing.T) {
	address := startTokenServer(t)
	opts, err := DialOptions("", false, "")
	if err != nil {
		t.Fatal(err)
	}
	_, err = getServerInfo(t, address, opts)
	if status.Code(err) != codes.Unauthenticated {
		t.Fatalf("expected Unauthenticated, got %v", err)
	}
}

func TestReadTokenFileTrimsWhitespace(t *testing.T) {
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte(testToken+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	token, err := ReadTokenFile(path)
	if err != nil || token != testToken {
		t.Fatalf("got %q, %v", token, err)
	}
}

func TestWithTLSRefusesAFileWithoutACertificate(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(path, []byte("not a certificate"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := WithTLS(path); err == nil {
		t.Fatal("expected an error")
	}
}
