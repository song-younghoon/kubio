package main

import (
	"bufio"
	"crypto/tls"
	"crypto/x509"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestPortAndLoadLimits(t *testing.T) {
	for _, ports := range []string{"8080,8080", "8080,8081"} {
		c, e := configure(ports, "", 0, 12000, time.Second, 5*time.Second)
		if e != nil || len(c.ports) != 2 {
			t.Fatal(c, e)
		}
	}
	for _, ports := range []string{"127.0.0.1:8080,8081", "8080,65536", "1,2", "8080", "", "8080,8080,8081"} {
		if _, e := configure(ports, "", 0, 0, time.Second, time.Second); e == nil {
			t.Fatal(ports)
		}
	}
	for _, rate := range []int64{0, 12000} {
		if _, e := configure("8080,8081", "", 0, rate, time.Second, 6*time.Second); e == nil {
			t.Error("long measurement accepted")
		}
	}
	if _, e := configure("8080,8081", "", 0, 6000, time.Second, time.Second); e == nil {
		t.Error("wrong total rate accepted")
	}
	if _, e := configure("8080", "", 1, 0, time.Second, time.Second); e == nil {
		t.Error("missing CA")
	}
	if _, e := configure("8080", "bogus", 2, 0, time.Second, time.Second); e == nil {
		t.Error("invalid h2 layout")
	}
}

func TestScheduleAndGates(t *testing.T) {
	p := phase{start: time.Now(), count: 60000}
	for i := int64(0); i < p.count; i++ {
		when, ok := p.ticket(12000, int(i%2))
		if !ok || when.Sub(p.start) != time.Duration(i*1e9/12000) {
			t.Fatal(i, when)
		}
	}
	for i := range 2 {
		if _, ok := p.ticket(12000, i); ok {
			t.Error("too many tickets", i)
		}
	}
	in := bufio.NewScanner(strings.NewReader("go\nstop\n"))
	if expect(in, "go") != nil || expect(in, "stop") != nil || expect(in, "go") == nil {
		t.Error("bad barrier")
	}
}

func TestPooledPercentileAndAccounting(t *testing.T) {
	var a, b stats
	for i := range 1000 {
		d := time.Millisecond
		if i >= 985 {
			d = 10 * time.Millisecond
		}
		a.total.add(d)
		a.launch.add(0)
		a.service.add(d)
		b.launch.add(0)
		b.service.add(2 * time.Millisecond)
		a.ok++
		b.total.add(2 * time.Millisecond)
		b.ok++
	}
	a.failed = 1
	a.timeouts = 1
	p := phase{count: 2010, samples: []*streams{{workers: []stats{a}}, {workers: []stats{b}}}}
	c := config{ports: []int{8000, 8001}}
	sockets := []*socket{{lane: 0, port: 8000}, {lane: 1, port: 8001}}
	v := p.report(c, sockets, 2*time.Second, "result")
	// A p99 = 10 ms, B p99 = 2 ms. 15 slow responses / 2,000 are below 1%.
	if v["ok"] != int64(2000) || v["missed"] != int64(9) || v["errors"] != int64(1) || v["timeouts"] != int64(1) || v["rps"] != 1000.0 {
		t.Fatal(v)
	}
	if p := v["p99_ms"].(float64); p < 2 || p > 2.016 {
		t.Fatalf("unpooled p99 %f", p)
	}
	var count int64
	for _, n := range v["histogram"].(map[int64]int64) {
		count += n
	}
	if count != 2000 {
		t.Fatalf("wrong histogram size %d", count)
	}
	lanes := v["lanes"].([]object)
	if lanes[0]["missed"] != int64(4) || lanes[1]["missed"] != int64(5) {
		t.Fatal(lanes)
	}
}

func TestContentAndProtocol(t *testing.T) {
	data := strings.Repeat("0123456789abcdef", 64)
	header := http.Header{"Content-Type": []string{mime}}
	check := func(body string, status int, h2 bool, state *tls.ConnectionState) bool {
		version := "HTTP/1.1"
		if state != nil {
			version = "HTTP/2.0"
		}
		r := &http.Response{Header: header, Body: io.NopCloser(strings.NewReader(body)), Proto: version,
			StatusCode: status, ContentLength: -1, TLS: state}
		ok, _ := verified(r, h2, make([]byte, 1025))
		return ok
	}
	if !check(data, 200, false, nil) || check(data, 403, false, nil) || check(data, 200, true, nil) {
		t.Fatal("invalid status or protocol")
	}
	for _, body := range []string{data[:1000], data + "x", "x" + data[1:]} {
		if check(body, 200, false, nil) {
			t.Fatal("accepted corrupted response")
		}
	}
	state := &tls.ConnectionState{Version: tls.VersionTLS13, NegotiatedProtocol: "h2"}
	if check(data, 200, true, state) {
		t.Fatal("unverified TLS")
	}
	state.VerifiedChains = [][]*x509.Certificate{{new(x509.Certificate)}}
	if !check(data, 200, true, state) {
		t.Fatal("expected verified TLS h2")
	}
	state.NegotiatedProtocol = "http/1.1"
	if check(data, 200, true, state) {
		t.Fatal("wrong ALPN")
	}
	header.Set("Content-Encoding", "gzip")
	if check(data, 200, false, nil) {
		t.Fatal("unrequested compression")
	}
}
