// Local HTTP/1.1 and HTTPS (h1 or h2) GET benchmark. See bench/load.md for accounting rules.
package main

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"math/bits"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

var (
	endpoint     = flag.String("url", "", "absolute HTTP or HTTPS URL with loopback IP")
	host         = flag.String("host", "localhost", "HTTP Host and TLS server name")
	ca           = flag.String("ca", "", "trusted PEM for HTTPS (required)")
	proto        = flag.String("proto", "h1", "h1 or h2 (h2 requires HTTPS)")
	interval     = flag.Duration("interval", 0, "scheduled reporting interval (e.g. 60s)")
	intervals    = flag.String("intervals", "", "new file for JSON Lines interval results")
	concurrency  = flag.Int("concurrency", 32, "maximum simultaneous requests")
	duration     = flag.Duration("duration", time.Second, "measurement window")
	warmup       = flag.Duration("warmup", 500*time.Millisecond, "excluded warmup")
	timeout      = flag.Duration("timeout", 3*time.Second, "per-request timeout")
	rate         = flag.Int64("rate", 0, "scheduled requests/sec or 0 for closed loop")
	digest       = flag.String("sha256", "", "expected SHA-256 in hex")
	status       = flag.Int("status", http.StatusOK, "expected status code")
	requireGzip  = flag.Bool("gzip", false, "require gzip encoding and hash the decoded body")
	mime         = flag.String("type", "", "expected Content-Type (empty disables)")
	maxBytes     = flag.Int64("max-bytes", 16<<20, "maximum response bytes")
	pid          = flag.Int("pid", 0, "server PID for Linux /proc sampling")
	tree         = flag.Bool("tree", false, "sample process trees and dedicated kubio-m8 scopes, trace HTTP reuse")
	originPID    = flag.Int("origin-pid", 0, "separate proxy origin PID (requires -tree)")
	maxClientRSS = flag.Int64("max-client-rss-kib", 512*1024, "stop if load generator exceeds this RSS in KiB")
	maxRSS       = flag.Int64("max-rss-kib", 1024*1024, "stop if server RSS exceeds this many KiB")
)

type result struct {
	Protocol      string     `json:"protocol"`
	TLSVersion    string     `json:"tls_version"`
	ALPN          string     `json:"alpn"`
	Reused        int64      `json:"reused"`
	Planned       int64      `json:"planned"`
	LaunchP99     float64    `json:"launch_p99_ms"`
	ServiceP99    float64    `json:"service_p99_ms"`
	PeakClientRSS int64      `json:"peak_client_rss_kib"`
	ClientFDs     int        `json:"peak_client_fds"`
	RPS           float64    `json:"rps"`
	P50           float64    `json:"p50_ms"`
	P95           float64    `json:"p95_ms"`
	P99           float64    `json:"p99_ms"`
	OK            int64      `json:"ok"`
	Errors        int64      `json:"errors"`
	Timeouts      int64      `json:"timeouts"`
	Missed        int64      `json:"missed"`
	MiBs          float64    `json:"mib_s"`
	Seconds       float64    `json:"seconds"`
	CPU           float64    `json:"cpu_s"`
	ServerCPU     float64    `json:"server_cpu_s"`
	RSS           int64      `json:"rss_kib"`
	PeakRSS       int64      `json:"peak_rss_kib"`
	FDs           int        `json:"fds"`
	Server        *resources `json:"server,omitempty"`
	Client        *resources `json:"client,omitempty"`
	Origin        *resources `json:"origin,omitempty"`
}

type sample struct {
	cpuUS              int64
	rssKiB             int64
	fds                int
	start              string
	members            map[int]string // PID -> kernel start tick, to detect worker replacement
	pssKiB             int64          // -1 if /proc access is restricted
	scope              string
	memoryKiB, peakKiB int64
}

func processSample(id int, limit int64) (sample, error) {
	if id == 0 {
		return sample{}, nil
	}
	prefix := fmt.Sprintf("/proc/%d/", id)
	stat, err := os.ReadFile(prefix + "stat")
	if err != nil {
		return sample{}, err
	}
	// After the final ')' of comm, state is field 3.
	fields := strings.Fields(string(stat[strings.LastIndexByte(string(stat), ')')+1:]))
	if len(fields) < 22 {
		return sample{}, errors.New("invalid /proc stat")
	}
	utime, err := strconv.ParseInt(fields[11], 10, 64)
	if err != nil {
		return sample{}, err
	}
	stime, err := strconv.ParseInt(fields[12], 10, 64)
	if err != nil {
		return sample{}, err
	}
	pages, err := strconv.ParseInt(fields[21], 10, 64)
	if err != nil {
		return sample{}, err
	}
	files, err := os.ReadDir(prefix + "fd")
	if err != nil {
		return sample{}, err
	}
	// Linux x86_64 reports user CPU ticks at USER_HZ = 100.
	s := sample{cpuUS: (utime + stime) * 10_000, rssKiB: pages * int64(os.Getpagesize()) / 1024, fds: len(files), start: fields[19]}
	if s.rssKiB > limit {
		return s, fmt.Errorf("PID %d exceeded RSS limit %d KiB", id, limit)
	}
	return s, nil
}

func field(path, key string) (int64, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return 0, err
	}
	for line := range strings.SplitSeq(string(data), "\n") {
		name, value, ok := strings.Cut(line, " ")
		if ok && name == key {
			num := strings.Fields(value)
			if len(num) != 0 {
				return strconv.ParseInt(num[0], 10, 64)
			}
		}
	}
	return 0, fmt.Errorf("missing %s in %s", key, path)
}

// Only use the harness's private scopes. A shell's inherited cgroup also
// contains the controller and other jobs, so it cannot be used here.
func scopeFor(id int) string {
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/cgroup", id))
	if err != nil {
		return ""
	}
	path, ok := strings.CutPrefix(strings.TrimSpace(string(b)), "0::/")
	if ok && filepath.IsLocal(path) && strings.HasPrefix(filepath.Base(path), "kubio-m8-") && strings.HasSuffix(path, ".scope") {
		return filepath.Join("/sys/fs/cgroup", path)
	}
	return ""
}

func (s *sample) readScope() error {
	cpu, err := field(s.scope+"/cpu.stat", "usage_usec")
	if err != nil {
		return err
	}
	s.cpuUS = cpu
	for name, dst := range map[string]*int64{"memory.current": &s.memoryKiB, "memory.peak": &s.peakKiB} {
		b, err := os.ReadFile(s.scope + "/" + name)
		if err != nil {
			return err
		}
		n, err := strconv.ParseInt(strings.TrimSpace(string(b)), 10, 64)
		if err != nil {
			return err
		}
		*dst = (n + 1023) / 1024
	}
	return nil
}

func (s *sample) collect(id int) error {
	if _, seen := s.members[id]; seen {
		return nil
	}
	p, err := processSample(id, 1<<62)
	if err != nil {
		return err
	}
	s.members[id] = p.start
	s.cpuUS += p.cpuUS
	s.rssKiB += p.rssKiB
	s.fds += p.fds
	prefix := fmt.Sprintf("/proc/%d/", id)
	if pss, err := field(prefix+"smaps_rollup", "Pss:"); err != nil {
		s.pssKiB = -1
	} else if s.pssKiB >= 0 {
		s.pssKiB += pss
	}
	// A worker may be forked by any thread, not just the group leader.
	threads, err := os.ReadDir(prefix + "task")
	if err != nil {
		return err
	}
	for _, t := range threads {
		b, err := os.ReadFile(prefix + "task/" + t.Name() + "/children")
		if os.IsNotExist(err) {
			continue // transient thread
		}
		if err != nil {
			return err
		}
		for _, token := range strings.Fields(string(b)) {
			child, err := strconv.Atoi(token)
			if err != nil {
				return err
			}
			if err := s.collect(child); err != nil {
				return err
			}
		}
	}
	return nil
}

func treeSample(id int, limit int64) (sample, error) {
	s := sample{members: make(map[int]string), scope: scopeFor(id)}
	if err := s.collect(id); err != nil {
		return s, err
	}
	memory := s.pssKiB
	if s.scope != "" {
		if err := s.readScope(); err != nil {
			return s, err
		}
		memory = max(s.memoryKiB, s.peakKiB)
	} else if memory < 0 {
		memory = s.rssKiB
	}
	if memory > limit {
		return s, fmt.Errorf("PID %d tree memory %d KiB exceeded limit %d KiB", id, memory, limit)
	}
	return s, nil
}

type resources struct {
	CPU         float64 `json:"cpu_s"`
	Scope       string  `json:"cgroup"`
	Memory      *int64  `json:"memory_current_kib"`
	MemoryPeak  *int64  `json:"memory_peak_kib"`
	PeakCurrent *int64  `json:"peak_current_kib"`
	PeakPSS     *int64  `json:"peak_pss_kib"`
	PeakRSS     int64   `json:"peak_rss_kib"`
	PeakFDs     int     `json:"peak_fds"`
	Processes   int     `json:"processes"`
	Churn       bool    `json:"churn"`
	Samples     int     `json:"samples"`
}

func observeTree(dst **resources, first, now sample) {
	if *dst == nil {
		*dst = &resources{Scope: first.scope, PeakPSS: new(int64)}
		if first.scope != "" {
			(*dst).PeakCurrent = new(int64)
		}
	}
	r := *dst
	r.CPU = float64(now.cpuUS-first.cpuUS) / 1e6
	r.Churn = r.Churn || !maps.Equal(first.members, now.members)
	r.Processes = max(r.Processes, len(now.members))
	r.PeakRSS = max(r.PeakRSS, now.rssKiB)
	r.PeakFDs = max(r.PeakFDs, now.fds)
	if now.pssKiB < 0 {
		r.PeakPSS = nil
	} else if r.PeakPSS != nil {
		*r.PeakPSS = max(*r.PeakPSS, now.pssKiB)
	}
	if r.PeakCurrent != nil {
		r.Memory, r.MemoryPeak = &now.memoryKiB, &now.peakKiB
		*r.PeakCurrent = max(*r.PeakCurrent, now.memoryKiB)
	}
	r.Samples++
}

func cpuSeconds() float64 {
	var r syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &r); err != nil {
		panic(err)
	}
	return float64(r.Utime.Nano()+r.Stime.Nano()) / 1e9
}

// Each power-of-two interval has 128 buckets. Record the upper bound,
// with less than 0.8% quantization error for latencies >= 256 ns.
type histogram [8192]int64

func (h *histogram) add(ns uint64) {
	exp := max(0, bits.Len64(ns)-8)
	h[exp*128+int(ns>>exp)]++
}

func (h *histogram) percentile(p, total int64) float64 {
	if total == 0 {
		return 0
	}
	rank := (p*total + 99) / 100
	for i, n := range h {
		rank -= n
		if rank <= 0 {
			exp := max(0, i/128-1)
			return float64(((int64(i-exp*128)+1)<<exp)-1) / 1e6
		}
	}
	panic("latency count mismatch")
}

// Keep the hot path private to each worker. Merge once per reporting
// interval, without allocating a histogram per worker per minute.
type stats struct {
	ok, failures, timeouts, bytes, reused int64
	protocol, tlsVersion, alpn            string
	latencies, launch, service            histogram
}

func (s *stats) merge(w *stats) {
	if s.ok == 0 {
		s.protocol, s.tlsVersion, s.alpn = w.protocol, w.tlsVersion, w.alpn
	}
	s.ok += w.ok
	s.failures += w.failures
	s.timeouts += w.timeouts
	s.bytes += w.bytes
	s.reused += w.reused
	for i := range s.latencies {
		s.latencies[i] += w.latencies[i]
		s.launch[i] += w.launch[i]
		s.service[i] += w.service[i]
	}
}

func (s *stats) finish(out *result, scheduled int64, seconds float64) {
	out.Protocol, out.TLSVersion, out.ALPN = s.protocol, s.tlsVersion, s.alpn
	out.OK, out.Errors, out.Timeouts, out.Reused = s.ok, s.failures, s.timeouts, s.reused
	out.Planned = scheduled
	if *rate > 0 {
		out.Missed = scheduled - out.OK - out.Errors
	}
	out.Seconds = seconds
	out.RPS = float64(out.OK) / seconds
	out.MiBs = float64(s.bytes) / (1 << 20) / seconds
	out.P50 = s.latencies.percentile(50, out.OK)
	out.P95 = s.latencies.percentile(95, out.OK)
	out.P99 = s.latencies.percentile(99, out.OK)
	out.LaunchP99 = s.launch.percentile(99, out.OK)
	out.ServiceP99 = s.service.percentile(99, out.OK)
}

type bucket struct {
	mu        sync.Mutex
	complete  atomic.Int32
	stats     stats
	resources result
}

func (b *bucket) submit(w *stats) {
	b.mu.Lock()
	b.stats.merge(w)
	b.mu.Unlock()
	b.complete.Add(1)
}

func protocolOK(res *http.Response) bool {
	if *ca == "" {
		return res.TLS == nil && res.Proto == "HTTP/1.1"
	}
	return res.TLS != nil && len(res.TLS.VerifiedChains) > 0 && res.TLS.Version == tls.VersionTLS13 &&
		((*proto == "h1" && res.Proto == "HTTP/1.1" && res.TLS.NegotiatedProtocol == "http/1.1") ||
			(*proto == "h2" && res.Proto == "HTTP/2.0" && res.TLS.NegotiatedProtocol == "h2"))
}

func drive(ctx context.Context, client *http.Client, expected [32]byte,
	start time.Time, end time.Time, scheduled int64, next *atomic.Int64, buckets []bucket) {
	var w stats
	pos := 0
	// Each worker consumes strictly increasing ticket numbers. Its previous
	// bucket is final once the next ticket belongs to a subsequent bucket.
	advance := func(to int) {
		for pos < to {
			buckets[pos].submit(&w)
			pos++
			w = stats{}
		}
	}
	defer advance(len(buckets))
	var reused atomic.Bool
	if *ca != "" || *tree {
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
			GotConn: func(info httptrace.GotConnInfo) { reused.Store(info.Reused) },
		})
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, *endpoint, nil)
	if err != nil {
		panic(err)
	}
	req.Host = *host
	hasher := sha256.New()
	buf := make([]byte, 32<<10)
	for ctx.Err() == nil {
		due := time.Now()
		if *rate > 0 {
			index := next.Add(1) - 1
			if index >= scheduled {
				return
			}
			if len(buckets) > 1 {
				advance(int(index / (scheduled / int64(len(buckets)))))
			}
			due = start.Add(time.Duration(index * 1e9 / *rate))
			if wait := time.Until(due); wait > 0 {
				select {
				case <-ctx.Done():
					return
				case <-time.After(wait):
				}
			}
		}
		launch := time.Now()
		if !launch.Before(end) {
			return
		}
		res, err := client.Do(req)
		var n int64
		ok := false
		if err == nil {
			hasher.Reset()
			// Go's transport decodes negotiated gzip before applying this cap.
			n, err = io.CopyBuffer(hasher, io.LimitReader(res.Body, *maxBytes+1), buf)
			res.Body.Close()
			var actual [32]byte
			hasher.Sum(actual[:0])
			ok = err == nil && n <= *maxBytes && actual == expected && res.StatusCode == *status &&
				protocolOK(res) && res.Uncompressed == *requireGzip && res.Header.Get("Content-Encoding") == "" &&
				(*mime == "" || strings.EqualFold(*mime, res.Header.Get("Content-Type")))
		}
		if !ok {
			w.failures++
			var netErr net.Error
			if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &netErr) && netErr.Timeout()) {
				w.timeouts++
			}
			continue
		}
		done := time.Now()
		if w.ok == 0 {
			w.protocol = res.Proto
			if res.TLS != nil {
				w.tlsVersion, w.alpn = tls.VersionName(res.TLS.Version), res.TLS.NegotiatedProtocol
			}
		}
		if reused.Load() {
			w.reused++
		}
		w.ok++
		w.bytes += n
		w.latencies.add(uint64(done.Sub(due)))
		w.launch.add(uint64(launch.Sub(due)))
		w.service.add(uint64(done.Sub(launch)))
	}
}

type usage struct {
	server, client, origin sample
	cpu                    float64
}

func sampleUsage() (usage, error) {
	if *tree {
		var u usage
		for _, role := range []struct {
			target *sample
			id     int
			limit  int64
		}{{&u.server, *pid, *maxRSS}, {&u.origin, *originPID, *maxRSS}, {&u.client, os.Getpid(), *maxClientRSS}} {
			if role.id == 0 {
				continue
			}
			s, err := treeSample(role.id, role.limit)
			if err != nil {
				return u, err
			}
			for _, other := range []int{*pid, *originPID, os.Getpid()} {
				if other != 0 && other != role.id && (s.members[other] != "" || (s.scope != "" && scopeFor(other) == s.scope)) {
					return u, errors.New("resource scopes overlap")
				}
			}
			*role.target = s
		}
		if u.client.scope == "" {
			u.client.cpuUS = int64(cpuSeconds() * 1e6)
		}
		u.cpu = float64(u.client.cpuUS) / 1e6
		return u, nil
	}
	server, err := processSample(*pid, *maxRSS)
	if err != nil {
		return usage{}, err
	}
	client, err := processSample(os.Getpid(), *maxClientRSS)
	return usage{server: server, client: client, cpu: cpuSeconds()}, err
}

func (out *result) observe(initial, current usage) {
	out.CPU = current.cpu - initial.cpu
	out.ServerCPU = float64(current.server.cpuUS-initial.server.cpuUS) / 1e6
	out.RSS = current.server.rssKiB
	out.PeakRSS = max(out.PeakRSS, out.RSS)
	out.FDs = max(out.FDs, current.server.fds)
	out.PeakClientRSS = max(out.PeakClientRSS, current.client.rssKiB)
	out.ClientFDs = max(out.ClientFDs, current.client.fds)
	if *tree {
		observeTree(&out.Server, initial.server, current.server)
		observeTree(&out.Client, initial.client, current.client)
		if *originPID != 0 {
			observeTree(&out.Origin, initial.origin, current.origin)
		}
	}
}

type intervalRow struct {
	Index int `json:"interval_index"`
	result
}

func run(client *http.Client, expected [32]byte, window time.Duration, log *json.Encoder) (result, error) {
	var out result
	count := 1
	if log != nil {
		count = int(window / *interval)
	}
	buckets := make([]bucket, count)
	ctx, cancel := context.WithCancel(context.Background())
	var next atomic.Int64
	scheduled := (window.Nanoseconds()**rate + 1e9 - 1) / 1e9
	initial, err := sampleUsage()
	if err != nil {
		cancel()
		return out, err
	}
	out.observe(initial, initial)
	buckets[0].resources.observe(initial, initial)
	start := time.Now()
	end := start.Add(window)
	var wg sync.WaitGroup
	for range *concurrency {
		wg.Add(1)
		go func() {
			defer wg.Done()
			drive(ctx, client, expected, start, end, scheduled, &next, buckets)
		}()
	}
	done := make(chan struct{})
	go func() {
		wg.Wait()
		select {
		case <-ctx.Done():
		case <-time.After(max(0, time.Until(end))):
		}
		close(done)
	}()
	defer func() { cancel(); <-done }()
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()

	// Resource deltas follow wall time. Request counters follow due time,
	// even when a response drains across one or more interval boundaries.
	previous := initial
	sampled, emitted := 0, 0
	for {
		finished := false
		select {
		case <-done:
			finished = true
		case <-ticker.C:
		}
		current, err := sampleUsage()
		if err != nil {
			return out, err
		}
		elapsed := time.Since(start)
		out.observe(initial, current)
		if log != nil {
			buckets[sampled].resources.observe(previous, current)
			if sampled < count-1 && elapsed >= time.Duration(sampled+2)**interval {
				return out, errors.New("resource sampler missed an entire reporting interval")
			}
			if sampled < count-1 && elapsed >= time.Duration(sampled+1)**interval {
				sampled++
				previous = current
				buckets[sampled].resources.observe(previous, current)
			}
			if finished {
				sampled = count
			}
			for emitted < sampled && buckets[emitted].complete.Load() == int32(*concurrency) {
				b := &buckets[emitted]
				row := intervalRow{emitted, b.resources}
				b.stats.finish(&row.result, scheduled/int64(count), interval.Seconds())
				if err := log.Encode(row); err != nil {
					return out, err
				}
				if row.OK == 0 || row.Errors*20 > row.OK+row.Errors {
					return out, fmt.Errorf("interval %d had no success or over 5%% failed attempts", emitted)
				}
				emitted++
			}
		}
		if finished {
			var total stats
			for i := range buckets {
				total.merge(&buckets[i].stats)
			}
			total.finish(&out, scheduled, elapsed.Seconds())
			return out, nil
		}
	}
}

func newClient() (*http.Client, error) {
	u, err := url.Parse(*endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil || u.Fragment != "" || u.Hostname() == "" {
		return nil, errors.New("expected absolute http:// or https:// URL with numeric loopback address")
	}
	addr, err := netip.ParseAddr(u.Hostname())
	if err != nil || !addr.IsLoopback() || addr.Zone() != "" {
		return nil, errors.New("numeric loopback address required")
	}
	if *concurrency < 1 || *concurrency > 512 || *duration <= 0 || *duration > 30*time.Minute ||
		*warmup < 0 || *warmup > 5*time.Minute || *timeout <= 0 || *timeout > 30*time.Second ||
		*rate < 0 || *rate > 1_000_000 || *pid < 0 || *maxRSS < 1 || *maxClientRSS < 1 ||
		*maxBytes < 1 || *maxBytes > 1<<30 || *status < 100 || *status > 599 || *host == "" {
		return nil, errors.New("invalid limits, see bench/load.md")
	}
	if (*tree && (*pid == 0 || *pid == os.Getpid())) ||
		(*originPID != 0 && (!*tree || *originPID < 0 || *originPID == *pid || *originPID == os.Getpid())) {
		return nil, errors.New("-tree requires -pid and optional distinct -origin-pid")
	}
	if *interval < 0 || (*interval == 0) != (*intervals == "") ||
		(*interval > 0 && (*rate == 0 || *interval < time.Second || *duration%*interval != 0 ||
			*duration / *interval > 30 || *interval*time.Duration(*rate)%time.Second != 0)) {
		return nil, errors.New("supply -intervals and -interval >= 1s with fixed rate, integral requests, 1-30 equal intervals")
	}
	if (*ca != "") != (u.Scheme == "https") || (*proto != "h1" && *proto != "h2") || (*proto == "h2" && *ca == "") {
		return nil, errors.New("HTTPS requires -ca, HTTP requires h1 without -ca; -proto is h1 or h2")
	}
	protocols := &http.Protocols{}
	protocols.SetHTTP1(*proto == "h1")
	protocols.SetHTTP2(*proto == "h2")
	tr := &http.Transport{
		Protocols:    protocols,
		MaxIdleConns: *concurrency, MaxIdleConnsPerHost: *concurrency, MaxConnsPerHost: *concurrency,
		DisableCompression: !*requireGzip, IdleConnTimeout: 30 * time.Second, MaxResponseHeaderBytes: 64 << 10,
	}
	if *ca != "" {
		f, err := os.Open(*ca)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		pem, err := io.ReadAll(io.LimitReader(f, 1<<20+1))
		roots := x509.NewCertPool()
		if err != nil || len(pem) > 1<<20 || !roots.AppendCertsFromPEM(pem) {
			return nil, errors.New("invalid PEM CA or larger than 1 MiB")
		}
		name := *host
		if h, _, err := net.SplitHostPort(name); err == nil {
			name = h
		}
		alpn := "http/1.1"
		if *proto == "h2" {
			alpn = "h2"
		}
		tr.TLSClientConfig = &tls.Config{
			RootCAs: roots, ServerName: name, MinVersion: tls.VersionTLS13, NextProtos: []string{alpn},
			VerifyConnection: func(c tls.ConnectionState) error {
				if c.NegotiatedProtocol != alpn {
					return fmt.Errorf("expected ALPN %s, got %q", alpn, c.NegotiatedProtocol)
				}
				return nil
			},
		}
	}
	return &http.Client{
		Transport: tr, Timeout: *timeout,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse },
	}, nil
}

func execute() error {
	if flag.NArg() != 0 {
		return errors.New("unexpected argument")
	}
	hash, err := hex.DecodeString(*digest)
	if err != nil || len(hash) != 32 {
		return errors.New("supply -sha256 with 64 hex digits")
	}
	expected := [32]byte(hash)
	client, err := newClient()
	if err != nil {
		return err
	}
	defer client.CloseIdleConnections()
	var log *json.Encoder
	if *intervals != "" {
		file, err := os.OpenFile(*intervals, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return err
		}
		defer file.Close()
		log = json.NewEncoder(file)
	}
	if *warmup > 0 {
		warm, err := run(client, expected, *warmup, nil)
		if err != nil {
			return err
		}
		if *ca != "" && warm.OK == 0 {
			return errors.New("no successful, verified HTTPS warmup requests")
		}
	}
	measured, err := run(client, expected, *duration, log)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(measured)
}

func main() {
	flag.Parse()
	if err := execute(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
}
