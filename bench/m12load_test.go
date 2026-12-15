package main

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

// The offline checks need a parseable local CA, no listener or system trust.
func testCA(t *testing.T) string {
	t.Helper()
	public, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ca := &x509.Certificate{SerialNumber: big.NewInt(1), IsCA: true, BasicConstraintsValid: true,
		KeyUsage: x509.KeyUsageCertSign, NotAfter: time.Now().Add(time.Hour)}
	cert, err := x509.CreateCertificate(rand.Reader, ca, ca, public, key)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert}), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestM12LaneLayout(t *testing.T) {
	ca := testCA(t)
	for _, tc := range []struct {
		endpoints, ca, alpn, proto, version string
		h2, perLane, width                  int
		ports                               []int
	}{
		{"8080,8081", "", "", "HTTP/1.1", "", 0, 16, 1, []int{8080, 8081}},
		{"8080,8080", ca, "http/1.1", "HTTP/1.1", "TLS 1.3", 0, 16, 1, []int{8080, 8080}},
		{"8081,8080", ca, "http/1.1", "HTTP/1.1", "TLS 1.3", 0, 16, 1, []int{8081, 8080}},
		{"8080,8080", ca, "h2", "HTTP/2.0", "TLS 1.3", 4, 1, 8, []int{8080, 8080, 8080, 8080}},
		{"8081,8080", ca, "h2", "HTTP/2.0", "TLS 1.3", 4, 1, 8, []int{8081, 8080, 8081, 8080}},
	} {
		c, err := configure(tc.endpoints, tc.ca, tc.h2, 0, time.Second, 5*time.Second)
		if err != nil || !slices.Equal(c.ports, tc.ports) || c.alpn != tc.alpn || (c.tls == nil) != (tc.ca == "") {
			t.Fatalf("case %+v returned %+v, %v", tc, c, err)
		}
		if c.tls != nil && (c.tls.InsecureSkipVerify || c.tls.ServerName != host || c.tls.RootCAs == nil ||
			c.tls.MinVersion != tls.VersionTLS13 || !slices.Equal(c.tls.NextProtos, []string{tc.alpn})) {
			t.Fatalf("unsafe TLS config for %+v", tc)
		}
		sockets := c.sockets()
		if len(sockets)*tc.width != 32 {
			t.Fatal("wrong socket count", len(sockets))
		}
		p := phase{}
		seenTLS := map[*tls.Config]bool{c.tls: true}
		for i, s := range sockets {
			tr := s.client.Transport.(*http.Transport)
			if s.lane != i/tc.perLane || s.port != tc.ports[s.lane] || s.concurrency != tc.width ||
				tr.Protocols.HTTP1() != (tc.h2 == 0) || tr.Protocols.HTTP2() != (tc.h2 != 0) ||
				tr.MaxConnsPerHost != 1 || (tr.TLSClientConfig == nil) != (c.tls == nil) {
				t.Fatalf("wrong transport or layout for %+v, socket %d", tc, i)
			}
			if cfg := tr.TLSClientConfig; cfg != nil {
				if seenTLS[cfg] || !slices.Equal(cfg.NextProtos, c.tls.NextProtos) || cfg.RootCAs != c.tls.RootCAs {
					t.Fatal("shared or inconsistent TLS configuration", i)
				}
				seenTLS[cfg] = true
			}
			p.samples = append(p.samples, &streams{})
		}
		r := p.report(c, sockets, time.Second, "result")
		if r["protocol"] != tc.proto || r["alpn"] != tc.alpn || r["tls_version"] != tc.version ||
			len(r["lanes"].([]object)) != len(tc.ports) || r["client_connections"] != len(sockets) {
			t.Fatal("wrong protocol or distribution in report", r)
		}
	}
	for _, tc := range []struct {
		ports, ca string
		h2        int
		rate      int64
	}{
		{"8080", ca, 4, 0}, {"8080,8081", ca, 1, 0}, {"8080,8081", ca, 4, 12000}, {"8080,8081", "", 4, 0},
	} {
		if _, err := configure(tc.ports, tc.ca, tc.h2, tc.rate, time.Second, time.Second); err == nil {
			t.Fatal("invalid H2 configuration accepted", tc)
		}
	}
}

func TestM12VerifiedHTTPS(t *testing.T) {
	for alpn, proto := range map[string]string{"h2": "HTTP/2.0", "http/1.1": "HTTP/1.1"} {
		state := &tls.ConnectionState{Version: tls.VersionTLS13, NegotiatedProtocol: alpn,
			VerifiedChains: [][]*x509.Certificate{{new(x509.Certificate)}}}
		r := &http.Response{Proto: proto, TLS: state}
		if !validProtocol(r, alpn) || validProtocol(r, "") {
			t.Fatal("incorrect HTTPS recognition", alpn)
		}
		state.NegotiatedProtocol = ""
		if validProtocol(r, alpn) {
			t.Fatal("missing ALPN accepted", alpn)
		}
		state.NegotiatedProtocol = alpn
		state.Version = tls.VersionTLS12
		if validProtocol(r, alpn) {
			t.Fatal("unexpected TLS version accepted", alpn)
		}
		state.Version = tls.VersionTLS13
		state.VerifiedChains = nil
		if validProtocol(r, alpn) {
			t.Fatal("unverified TLS accepted", alpn)
		}
		r.TLS = nil
		if validProtocol(r, alpn) {
			t.Fatal("plaintext accepted", alpn)
		}
	}
}

func TestM12Redial(t *testing.T) {
	s := newSocket(0, 8080, 1, config{})
	sockets := []*socket{s}
	s.dials.Store(1)
	if err := checkDials(sockets); err != nil {
		t.Fatal(err)
	}
	// Preseed the first dial so that no network call is performed.
	tr := s.client.Transport.(*http.Transport)
	if _, err := tr.DialContext(context.Background(), "tcp", "127.0.0.1:8080"); err == nil || checkDials(sockets) == nil {
		t.Fatal("silent replacement allowed")
	}
}
