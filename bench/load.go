// Local HTTP/1.1 GET benchmark. See bench/load.md for accounting rules.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/bits"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

var (
	endpoint    = flag.String("url", "", "absolute HTTP URL with loopback IP")
	host        = flag.String("host", "localhost", "HTTP Host")
	concurrency = flag.Int("concurrency", 32, "maximum simultaneous requests")
	duration    = flag.Duration("duration", time.Second, "measurement window")
	warmup      = flag.Duration("warmup", 500*time.Millisecond, "excluded warmup")
	timeout     = flag.Duration("timeout", 3*time.Second, "per-request timeout")
	rate        = flag.Int64("rate", 0, "scheduled requests/sec or 0 for closed loop")
	digest      = flag.String("sha256", "", "expected SHA-256 in hex")
	status      = flag.Int("status", http.StatusOK, "expected status code")
	requireGzip = flag.Bool("gzip", false, "require gzip encoding and hash the decoded body")
	mime        = flag.String("type", "", "expected Content-Type (empty disables)")
	maxBytes    = flag.Int64("max-bytes", 16<<20, "maximum response bytes")
	pid         = flag.Int("pid", 0, "server PID for Linux /proc sampling")
	maxRSS      = flag.Int64("max-rss-kib", 1024*1024, "stop if server RSS exceeds this many KiB")
)

type result struct {
	RPS       float64 `json:"rps"`
	P50       float64 `json:"p50_ms"`
	P95       float64 `json:"p95_ms"`
	P99       float64 `json:"p99_ms"`
	OK        int64   `json:"ok"`
	Errors    int64   `json:"errors"`
	Timeouts  int64   `json:"timeouts"`
	Missed    int64   `json:"missed"`
	MiBs      float64 `json:"mib_s"`
	Seconds   float64 `json:"seconds"`
	CPU       float64 `json:"cpu_s"`
	ServerCPU float64 `json:"server_cpu_s"`
	RSS       int64   `json:"rss_kib"`
	PeakRSS   int64   `json:"peak_rss_kib"`
	FDs       int     `json:"fds"`
}

type sample struct {
	ticks  int64
	rssKiB int64
	fds    int
}

func serverSample() (sample, error) {
	if *pid == 0 {
		return sample{}, nil
	}
	prefix := fmt.Sprintf("/proc/%d/", *pid)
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
	s := sample{ticks: utime + stime, rssKiB: pages * int64(os.Getpagesize()) / 1024, fds: len(files)}
	if s.rssKiB > *maxRSS {
		return s, errors.New("server RSS limit exceeded")
	}
	return s, nil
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

type worker struct {
	ok, failures, timeouts, bytes int64
	latencies                     histogram
}

func (w *worker) drive(ctx context.Context, client *http.Client, expected [32]byte,
	start time.Time, end time.Time, scheduled int64, next *atomic.Int64) {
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
			due = start.Add(time.Duration(index * 1e9 / *rate))
			if wait := time.Until(due); wait > 0 {
				select {
				case <-ctx.Done():
					return
				case <-time.After(wait):
				}
			}
		}
		if !time.Now().Before(end) {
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
				res.Uncompressed == *requireGzip &&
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
		w.ok++
		w.bytes += n
		w.latencies.add(uint64(time.Since(due)))
	}
}

func run(client *http.Client, expected [32]byte, window time.Duration) (result, error) {
	var out result
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var next atomic.Int64
	workers := make([]worker, *concurrency)
	scheduled := (window.Nanoseconds()**rate + 1e9 - 1) / 1e9
	initial, err := serverSample()
	if err != nil {
		return out, err
	}
	out.PeakRSS = initial.rssKiB
	out.FDs = initial.fds
	cpu := cpuSeconds()
	start := time.Now()
	end := start.Add(window)
	var wg sync.WaitGroup
	for i := range workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			workers[i].drive(ctx, client, expected, start, end, scheduled, &next)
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
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	for {
		finished := false
		select {
		case <-done:
			finished = true
		case <-ticker.C:
		}
		current, err := serverSample()
		if err != nil {
			cancel()
			<-done
			return out, err
		}
		out.PeakRSS = max(out.PeakRSS, current.rssKiB)
		out.FDs = max(out.FDs, current.fds)
		if finished {
			out.Seconds = time.Since(start).Seconds()
			out.CPU = cpuSeconds() - cpu
			out.RSS = current.rssKiB
			// Linux x86_64 reports user CPU ticks at USER_HZ = 100.
			out.ServerCPU = float64(current.ticks-initial.ticks) / 100
			break
		}
	}
	var hist histogram
	var transferred int64
	for i := range workers {
		w := &workers[i]
		out.OK += w.ok
		out.Errors += w.failures
		out.Timeouts += w.timeouts
		transferred += w.bytes
		for b, count := range w.latencies {
			hist[b] += count
		}
	}
	if *rate > 0 {
		out.Missed = scheduled - out.OK - out.Errors
	}
	out.RPS = float64(out.OK) / out.Seconds
	out.MiBs = float64(transferred) / (1 << 20) / out.Seconds
	out.P50 = hist.percentile(50, out.OK)
	out.P95 = hist.percentile(95, out.OK)
	out.P99 = hist.percentile(99, out.OK)
	return out, nil
}

func main() {
	flag.Parse()
	fail := func(msg any) { fmt.Fprintln(os.Stderr, msg); os.Exit(2) }
	u, err := url.Parse(*endpoint)
	if err != nil || u.Scheme != "http" || u.User != nil || u.Fragment != "" || u.Hostname() == "" {
		fail("expected absolute http:// URL with numeric loopback address")
	}
	addr, err := netip.ParseAddr(u.Hostname())
	if err != nil || !addr.IsLoopback() || addr.Zone() != "" {
		fail("numeric loopback address required")
	}
	if *concurrency < 1 || *concurrency > 512 || *duration <= 0 || *duration > 10*time.Minute ||
		*warmup < 0 || *warmup > 5*time.Minute || *timeout <= 0 || *timeout > 30*time.Second ||
		*rate < 0 || *rate > 1_000_000 || *pid < 0 || *maxRSS < 1 || *maxBytes < 1 || *maxBytes > 1<<30 ||
		*status < 100 || *status > 599 || *host == "" || flag.NArg() != 0 {
		fail("invalid limits, see bench/load.md")
	}
	hash, err := hex.DecodeString(*digest)
	if err != nil || len(hash) != 32 {
		fail("supply -sha256 with 64 hex digits")
	}
	expected := [32]byte(hash)
	tr := &http.Transport{
		MaxIdleConns: *concurrency, MaxIdleConnsPerHost: *concurrency, MaxConnsPerHost: *concurrency,
		DisableCompression: !*requireGzip, IdleConnTimeout: 30 * time.Second, MaxResponseHeaderBytes: 64 << 10,
	}
	defer tr.CloseIdleConnections()
	client := &http.Client{
		Transport: tr, Timeout: *timeout,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse },
	}
	if *warmup > 0 {
		if _, err := run(client, expected, *warmup); err != nil {
			fail(err)
		}
	}
	measured, err := run(client, expected, *duration)
	if err != nil {
		fail(err)
	}
	if err := json.NewEncoder(os.Stdout).Encode(measured); err != nil {
		fail(err)
	}
}
