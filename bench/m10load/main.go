// M10 loopback load. Every lane uses the same monotonic clock and launch gate.
// Write "go" on stdin after ready, sample resources at done, then write "stop"
// after reading result. Connections remain open across the two load windows.
package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/bits"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	host = "manual.test"
	mime = "text/plain; charset=utf-8"
)

var expected = sha256.Sum256([]byte(strings.Repeat("0123456789abcdef", 64)))

// Same 128 subdivisions per power of two as bench/load.go. Keep integer ns
// upper bounds so a stored histogram can reproduce the pooled percentile.
type histogram [8192]int64

func (h *histogram) add(d time.Duration) {
	e := max(0, bits.Len64(uint64(d))-8)
	h[e*128+int(d>>e)]++
}

func upper(i int) int64 {
	e := max(0, i/128-1)
	return ((int64(i-e*128) + 1) << e) - 1
}

func (h *histogram) percentile(p, total int64) float64 {
	if total == 0 {
		return 0
	}
	rank := (p*total + 99) / 100
	for i, n := range h {
		rank -= n
		if rank <= 0 {
			return float64(upper(i)) / 1e6
		}
	}
	panic("missing latency samples")
}

type stats struct {
	ok, failed, reused, timeouts int64
	total, launch, service       histogram
}

func (s *stats) merge(other *stats) {
	s.ok += other.ok
	s.failed += other.failed
	s.reused += other.reused
	s.timeouts += other.timeouts
	for i := range s.total {
		s.total[i] += other.total[i]
		s.launch[i] += other.launch[i]
		s.service[i] += other.service[i]
	}
}

type object map[string]any

func (s *stats) report(planned int64, elapsed time.Duration) object {
	h := map[int64]int64{}
	for i, n := range s.total {
		if n > 0 {
			h[upper(i)] = n
		}
	}
	missed := int64(0)
	if planned > 0 {
		missed = planned - s.ok - s.failed
	}
	return object{
		"ok": s.ok, "errors": s.failed, "missed": missed, "timeouts": s.timeouts,
		"reused": s.reused, "planned": planned, "seconds": elapsed.Seconds(),
		"rps": float64(s.ok) / elapsed.Seconds(), "histogram": h,
		"p50_ms": s.total.percentile(50, s.ok), "p95_ms": s.total.percentile(95, s.ok),
		"p99_ms": s.total.percentile(99, s.ok), "launch_p99_ms": s.launch.percentile(99, s.ok),
		"service_p99_ms": s.service.percentile(99, s.ok),
	}
}

type config struct {
	ports []int
	rate  int64
	tls   *tls.Config
}

func configure(ports, ca string, h2 int, rate int64, warm, duration time.Duration) (config, error) {
	var c config
	if warm <= 0 || warm > 2*time.Second || duration <= 0 || duration > 5*time.Second ||
		(rate != 0 && rate != 12000) || (rate > 0 && (duration.Nanoseconds()*rate%2e9 != 0 || warm.Nanoseconds()*rate%2e9 != 0)) {
		return c, errors.New("require warmup <= 2s, duration <= 5s and rate 0 or 12000 with whole tickets per lane")
	}
	c.rate = rate
	for _, p := range strings.Split(ports, ",") {
		n, err := strconv.Atoi(p)
		if err != nil || n < 1024 || n > 65535 || strconv.Itoa(n) != p {
			return c, errors.New("invalid loopback port")
		}
		c.ports = append(c.ports, n)
	}
	if h2 == 0 && len(c.ports) == 2 && ca == "" {
		return c, nil
	}
	if (h2 != 1 && h2 != 4) || len(c.ports) != 1 || ca == "" || rate != 0 {
		return c, errors.New("expected two h1 ports, or one port with -h2-conns 1 or 4 and -ca")
	}
	f, err := os.Open(ca)
	if err != nil {
		return c, err
	}
	defer f.Close()
	pem, err := io.ReadAll(io.LimitReader(f, (1<<20)+1))
	roots := x509.NewCertPool()
	if err != nil || len(pem) > 1<<20 || !roots.AppendCertsFromPEM(pem) {
		return c, errors.New("invalid CA bundle")
	}
	c.tls = &tls.Config{RootCAs: roots, ServerName: host, MinVersion: tls.VersionTLS13, NextProtos: []string{"h2"}}
	for len(c.ports) < h2 {
		c.ports = append(c.ports, c.ports[0])
	}
	return c, nil
}

// One HTTP/1.1 transport per worker. For h2 each lane owns one TLS
// transport shared by its 32 or 8 workers. Refuse silent replacement.
type socket struct {
	lane, port, concurrency int
	client                  *http.Client
	local                   atomic.Int64
}

func newSocket(lane, port, concurrency int, secure *tls.Config) *socket {
	s := &socket{lane: lane, port: port, concurrency: concurrency}
	protocols := new(http.Protocols)
	protocols.SetHTTP1(secure == nil)
	protocols.SetHTTP2(secure != nil)
	tr := &http.Transport{
		Protocols: protocols, TLSClientConfig: secure,
		MaxIdleConns: 1, MaxIdleConnsPerHost: 1, MaxConnsPerHost: 1,
		IdleConnTimeout: 30 * time.Second, DisableCompression: true, MaxResponseHeaderBytes: 64 << 10,
		DialContext: func(ctx context.Context, _, addr string) (net.Conn, error) {
			if addr != fmt.Sprintf("127.0.0.1:%d", port) || s.local.Load() != 0 {
				return nil, errors.New("unexpected destination or redial")
			}
			conn, err := (&net.Dialer{}).DialContext(ctx, "tcp4", addr)
			if err != nil {
				return nil, err
			}
			if !s.local.CompareAndSwap(0, int64(conn.LocalAddr().(*net.TCPAddr).Port)) {
				conn.Close()
				return nil, errors.New("duplicate connection")
			}
			return conn, nil
		},
	}
	s.client = &http.Client{Transport: tr, Timeout: 3 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return s
}

type streams struct {
	// Upper bound at the client from GotConn until body validation. This
	// does not identify wire-level h2 stream lifetimes or server maxima.
	busy, peak atomic.Int32
	workers    []stats
}

type phase struct {
	start           time.Time
	duration        time.Duration
	count           int64
	tickets         [4]atomic.Int64
	samples         []*streams
	ready, finished sync.WaitGroup
	begin           chan struct{}
}

func (p *phase) ticket(rate int64, lane int) (time.Time, bool) {
	if rate == 0 {
		return time.Now(), true
	}
	// Alternating slots on one 12k/s grid. Each lane owns 6k/s. A late
	// ticket may still run until the common end, matching bench/load.go.
	i := (p.tickets[lane].Add(1)-1)*2 + int64(lane)
	return p.start.Add(time.Duration(i * 1e9 / rate)), i < p.count
}

func validProtocol(r *http.Response, h2 bool) bool {
	if !h2 {
		return r.Proto == "HTTP/1.1" && r.TLS == nil
	}
	return r.Proto == "HTTP/2.0" && r.TLS != nil && len(r.TLS.VerifiedChains) > 0 && r.TLS.Version == tls.VersionTLS13 && r.TLS.NegotiatedProtocol == "h2"
}

func verified(r *http.Response, h2 bool, buf []byte) (bool, error) {
	// Require a clean end of message, including any trailers, after 1 KiB.
	n, err := io.ReadFull(r.Body, buf[:1024])
	if err != nil {
		return false, err
	}
	extra, err := r.Body.Read(buf[1024:])
	if extra != 0 || err != io.EOF {
		return false, err
	}
	return sha256.Sum256(buf[:n]) == expected &&
		r.StatusCode == http.StatusOK && validProtocol(r, h2) && !r.Uncompressed &&
		r.Header.Get("Content-Encoding") == "" && strings.EqualFold(r.Header.Get("Content-Type"), mime) &&
		(r.ContentLength == -1 || r.ContentLength == 1024), nil
}

func (p *phase) drive(c config, s *socket, group *streams, w *stats) {
	defer p.finished.Done()
	var reused atomic.Bool
	var acquired atomic.Bool
	ctx := httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
		GotConn: func(info httptrace.GotConnInfo) {
			if !acquired.CompareAndSwap(false, true) {
				panic("retried request")
			}
			if int64(info.Conn.LocalAddr().(*net.TCPAddr).Port) != s.local.Load() {
				panic("unexpected socket")
			}
			reused.Store(info.Reused)
			n := group.busy.Add(1)
			for peak := group.peak.Load(); n > peak && !group.peak.CompareAndSwap(peak, n); peak = group.peak.Load() {
			}
		},
	})
	scheme := "http"
	if c.tls != nil {
		scheme = "https"
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, fmt.Sprintf("%s://127.0.0.1:%d/api", scheme, s.port), nil)
	if err != nil {
		panic(err)
	}
	req.Host = host
	buf := make([]byte, 1025)
	p.ready.Done()
	<-p.begin
	end := p.start.Add(p.duration)
	for {
		due, ok := p.ticket(c.rate, s.lane)
		if !ok {
			return
		}
		if c.rate != 0 {
			time.Sleep(time.Until(due))
		}
		launch := time.Now()
		if !launch.Before(end) {
			return
		}
		r, err := s.client.Do(req)
		if err == nil {
			ok, err = verified(r, c.tls != nil, buf)
			r.Body.Close()
		} else {
			ok = false
		}
		done := time.Now()
		if acquired.Swap(false) {
			group.busy.Add(-1)
		} else {
			ok = false
		}
		if !ok {
			w.failed++
			var e net.Error
			if errors.As(err, &e) && e.Timeout() {
				w.timeouts++
			}
			continue
		}
		w.ok++
		if reused.Load() {
			w.reused++
		}
		w.total.add(done.Sub(due))
		w.launch.add(launch.Sub(due))
		w.service.add(done.Sub(launch))
	}
}

func prepare(c config, sockets []*socket, d time.Duration) *phase {
	p := &phase{duration: d, count: d.Nanoseconds() * c.rate / 1e9, begin: make(chan struct{})}
	for _, s := range sockets {
		group := &streams{workers: make([]stats, s.concurrency)}
		p.samples = append(p.samples, group)
		p.ready.Add(s.concurrency)
		p.finished.Add(s.concurrency)
		for i := range group.workers {
			go p.drive(c, s, group, &group.workers[i])
		}
	}
	p.ready.Wait()
	return p
}

func (p *phase) run() time.Duration {
	p.start = time.Now()
	close(p.begin)
	p.finished.Wait()
	time.Sleep(time.Until(p.start.Add(p.duration)))
	return time.Since(p.start)
}

func (p *phase) report(c config, sockets []*socket, elapsed time.Duration, event string) object {
	var total stats
	lanes := make([]stats, len(c.ports))
	var peers, summary []object
	for i, g := range p.samples {
		s := sockets[i]
		var counts stats
		for k := range g.workers {
			counts.merge(&g.workers[k])
		}
		lanes[s.lane].merge(&counts)
		peers = append(peers, object{"lane": s.lane, "port": s.port, "client_port": s.local.Load(), "ok": counts.ok,
			"errors": counts.failed, "reused": counts.reused, "peak": g.peak.Load(), "concurrency": s.concurrency})
	}
	for i := range lanes {
		total.merge(&lanes[i])
		v := lanes[i].report(p.count/int64(len(lanes)), elapsed)
		v["port"] = c.ports[i]
		summary = append(summary, v)
	}
	out := total.report(p.count, elapsed)
	out["event"], out["lanes"], out["sockets"], out["client_connections"] = event, summary, peers, len(peers)
	out["protocol"], out["alpn"], out["tls_version"] = "HTTP/1.1", "", ""
	if c.tls != nil {
		out["protocol"], out["alpn"], out["tls_version"] = "HTTP/2.0", "h2", "TLS 1.3"
	}
	return out
}

func expect(in *bufio.Scanner, command string) error {
	if !in.Scan() || in.Text() != command {
		return fmt.Errorf("expected %s on stdin", command)
	}
	return nil
}

func run() error {
	ports := flag.String("ports", "", "loopback ports, comma separated")
	h2 := flag.Int("h2-conns", 0, "number of TLS connections (1 or 4)")
	ca := flag.String("ca", "", "local certificate authority")
	rate := flag.Int64("rate", 0, "0 closed loop, 12000 scheduled per second")
	warm := flag.Duration("warmup", time.Second, "warmup per sample")
	duration := flag.Duration("duration", 5*time.Second, "measurement window")
	flag.Parse()
	if flag.NArg() != 0 {
		return errors.New("unexpected arguments")
	}
	c, err := configure(*ports, *ca, *h2, *rate, *warm, *duration)
	if err != nil {
		return err
	}
	in, out := bufio.NewScanner(os.Stdin), json.NewEncoder(os.Stdout)
	var sockets []*socket
	concurrency := 32 / len(c.ports)
	width := 1
	if c.tls != nil {
		width = concurrency
	}
	for lane, port := range c.ports {
		for n := 0; n < concurrency; n += width {
			s := newSocket(lane, port, width, c.tls)
			defer s.client.CloseIdleConnections()
			sockets = append(sockets, s)
		}
	}
	measure := prepare(c, sockets, *duration)
	w := prepare(c, sockets, *warm)
	warmElapsed := w.run()
	ready := w.report(c, sockets, warmElapsed, "ready")
	if ready["errors"] != int64(0) || ready["ok"] == int64(0) {
		return fmt.Errorf("warmup failed (%v errors)", ready["errors"])
	}
	for i, s := range sockets {
		if s.local.Load() == 0 || w.samples[i].peak.Load() == 0 {
			return errors.New("unused warmup socket")
		}
	}
	if err := out.Encode(ready); err != nil {
		return err
	}
	if err := expect(in, "go"); err != nil {
		return err
	}
	elapsed := measure.run()
	if err := out.Encode(object{"event": "done", "elapsed_ns": elapsed.Nanoseconds()}); err != nil {
		return err
	}
	if err := out.Encode(measure.report(c, sockets, elapsed, "result")); err != nil {
		return err
	}
	return expect(in, "stop")
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
