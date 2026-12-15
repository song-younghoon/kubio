package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync"
	"testing"
	"time"
)

func setFlag[T any](t *testing.T, target *T, value T) {
	t.Helper()
	old := *target
	*target = value
	t.Cleanup(func() { *target = old })
}

func verifiedServer(t *testing.T, h2 bool) {
	t.Helper()
	s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Host != "example.com" {
			w.WriteHeader(404)
		}
		io.WriteString(w, "ok")
	}))
	s.EnableHTTP2 = h2
	s.StartTLS()
	t.Cleanup(s.Close)
	path := filepath.Join(t.TempDir(), "trusted.pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: s.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	setFlag(t, endpoint, s.URL)
	setFlag(t, host, "example.com")
	setFlag(t, ca, path)
	if h2 {
		setFlag(t, proto, "h2")
	}
}

func TestVerifiedIntervals(t *testing.T) {
	for _, h2 := range []bool{false, true} {
		t.Run(fmt.Sprintf("h2-%t", h2), func(t *testing.T) {
			verifiedServer(t, h2)
			setFlag(t, interval, time.Second)
			setFlag(t, intervals, "intervals.jsonl")
			setFlag(t, duration, 2*time.Second)
			setFlag(t, rate, int64(4))
			setFlag(t, concurrency, 1)
			setFlag(t, pid, os.Getpid())
			client, err := newClient()
			if err != nil {
				t.Fatal(err)
			}
			defer client.CloseIdleConnections()
			hash := sha256.Sum256([]byte("ok"))
			warm, err := run(client, hash, 100*time.Millisecond, nil)
			if err != nil || warm.OK != 1 {
				t.Fatalf("warmup %+v %v", warm, err)
			}
			var lines bytes.Buffer
			total, err := run(client, hash, *duration, json.NewEncoder(&lines))
			if err != nil {
				t.Fatal(err)
			}
			protocol, alpn := "HTTP/1.1", "http/1.1"
			if h2 {
				protocol, alpn = "HTTP/2.0", "h2"
			}
			if total.OK != 8 || total.Planned != 8 || total.Reused != 8 || total.Errors != 0 || total.Missed != 0 || total.Seconds < 2 || total.TLSVersion != "TLS 1.3" || total.Protocol != protocol || total.ALPN != alpn {
				t.Fatalf("aggregate %+v", total)
			}
			log := json.NewDecoder(&lines)
			for i := range 2 {
				var row intervalRow
				if err := log.Decode(&row); err != nil {
					t.Fatal(err)
				}
				if row.Index != i || row.Planned != 4 || row.OK != 4 || row.Reused != 4 || row.Seconds != 1 || row.ALPN != alpn || row.ServiceP99 <= 0 || row.P99 < row.LaunchP99 || row.P99 < row.ServiceP99 || row.Protocol != protocol || row.PeakClientRSS == 0 || row.PeakRSS == 0 || row.FDs == 0 || row.ClientFDs == 0 {
					t.Fatalf("interval %+v", row)
				}
			}
			if err := log.Decode(&intervalRow{}); err != io.EOF {
				t.Fatal("extra result", err)
			}
		})
	}
}

func TestBounds(t *testing.T) {
	setFlag(t, endpoint, "http://127.0.0.1:1/")
	setFlag(t, rate, int64(10000))
	setFlag(t, duration, 30*time.Minute)
	setFlag(t, interval, time.Minute)
	setFlag(t, intervals, "sample.jsonl")
	if _, err := newClient(); err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(*testing.T){
		"no DNS":                   func(t *testing.T) { setFlag(t, endpoint, "http://localhost/") },
		"no non-loopback":          func(t *testing.T) { setFlag(t, endpoint, "http://192.0.2.1/") },
		"no non-loopback HTTPS":    func(t *testing.T) { setFlag(t, endpoint, "https://[2001:db8::1]/") },
		"no zone":                  func(t *testing.T) { setFlag(t, endpoint, "http://[::1%25eth0]/") },
		"no credentials":           func(t *testing.T) { setFlag(t, endpoint, "http://u:p@127.0.0.1/") },
		"no missing CA":            func(t *testing.T) { setFlag(t, endpoint, "https://127.0.0.1/") },
		"no HTTP CA":               func(t *testing.T) { setFlag(t, ca, "ca.pem") },
		"no h3":                    func(t *testing.T) { setFlag(t, proto, "h3") },
		"no h2c":                   func(t *testing.T) { setFlag(t, proto, "h2") },
		"time":                     func(t *testing.T) { setFlag(t, duration, 31*time.Minute); setFlag(t, interval, 31*time.Minute) },
		"concurrency":              func(t *testing.T) { setFlag(t, concurrency, 513) },
		"rate":                     func(t *testing.T) { setFlag(t, rate, int64(1_000_001)) },
		"timeout":                  func(t *testing.T) { setFlag(t, timeout, 31*time.Second) },
		"no closed-loop intervals": func(t *testing.T) { setFlag(t, rate, int64(0)) },
		"missing interval":         func(t *testing.T) { setFlag(t, interval, time.Duration(0)) },
		"missing file":             func(t *testing.T) { setFlag(t, intervals, "") },
		"partial interval":         func(t *testing.T) { setFlag(t, interval, 77*time.Second) },
		"fractional request": func(t *testing.T) {
			setFlag(t, rate, int64(1))
			setFlag(t, interval, 1500*time.Millisecond)
			setFlag(t, duration, 3*time.Second)
		},
		"many intervals":      func(t *testing.T) { setFlag(t, interval, time.Second) },
		"rss":                 func(t *testing.T) { setFlag(t, maxClientRSS, int64(0)) },
		"missing tree root":   func(t *testing.T) { setFlag(t, tree, true) },
		"origin without tree": func(t *testing.T) { setFlag(t, originPID, 2) },
		"overlapping root": func(t *testing.T) {
			setFlag(t, tree, true)
			setFlag(t, pid, 2)
			setFlag(t, originPID, 2)
		},
	} {
		t.Run(name, func(t *testing.T) {
			change(t)
			if _, err := newClient(); err == nil {
				t.Fatal("invalid run accepted")
			}
		})
	}
}

// The child holds real pages and FDs throughout both samples. Synchronizing
// over pipes separates the CPU burst from process startup and teardown.
func TestWorkerResources(t *testing.T) {
	if os.Getenv("KUBIO_TEST_CHILD") == "1" {
		data := make([]byte, 12<<20)
		for i := 0; i < len(data); i += os.Getpagesize() {
			data[i] = 1
		}
		var cmd [1]byte
		os.Stdout.Write(cmd[:])
		if _, err := io.ReadFull(os.Stdin, cmd[:]); err != nil {
			t.Fatal(err)
		}
		until := cpuSeconds() + .05
		for cpuSeconds() < until {
			data[0]++
		}
		os.Stdout.Write(cmd[:])
		io.ReadFull(os.Stdin, cmd[:])
		runtime.KeepAlive(data)
		return
	}
	worker := exec.Command(os.Args[0], "-test.run=^TestWorkerResources$")
	worker.Env = append(os.Environ(), "KUBIO_TEST_CHILD=1")
	commands, err := worker.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	events, err := worker.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := worker.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		commands.Close()
		worker.Wait()
	})
	parent := os.Getpid()
	snapshot := func() sample {
		var event [1]byte
		if _, err := io.ReadFull(events, event[:]); err != nil {
			t.Fatal(err)
		}
		s, err := treeSample(parent, 1<<30)
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	before := snapshot()
	if _, err := commands.Write([]byte{1}); err != nil {
		t.Fatal(err)
	}
	after := snapshot()
	root, err := processSample(parent, 1<<30)
	if err != nil {
		t.Fatal(err)
	}
	if after.members[worker.Process.Pid] == "" || after.rssKiB < root.rssKiB+8*1024 || after.fds < root.fds+3 || after.pssKiB < 8*1024 {
		t.Fatalf("missing worker memory or FDs, parent %+v vs tree %+v", root, after)
	}
	var r *resources
	observeTree(&r, before, before)
	observeTree(&r, before, after)
	if r.CPU < .03 || r.Processes < 2 || r.Churn || r.Samples != 2 || *r.PeakPSS < 8*1024 || r.PeakFDs < after.fds {
		t.Fatalf("incomplete worker observations %+v", r)
	}
	if _, err := treeSample(parent, 8*1024); err == nil {
		t.Fatal("tree memory limit not enforced")
	}
	after.members[worker.Process.Pid] = "replaced"
	observeTree(&r, before, after)
	if !r.Churn {
		t.Fatal("replacement not detected")
	}
}

func TestDedicatedScope(t *testing.T) {
	dir := t.TempDir()
	for name, value := range map[string]string{
		"cpu.stat":       "usage_usec 2000000\nuser_usec 1000000\n",
		"memory.current": "4096\n",
		"memory.peak":    "16384\n",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(value), 0600); err != nil {
			t.Fatal(err)
		}
	}
	first := sample{scope: dir, cpuUS: 1_000_000, memoryKiB: 8, peakKiB: 16, pssKiB: 3, rssKiB: 10}
	last := sample{scope: dir, pssKiB: 2, rssKiB: 9}
	if err := last.readScope(); err != nil {
		t.Fatal(err)
	}
	var r *resources
	observeTree(&r, first, first)
	observeTree(&r, first, last)
	if r.CPU != 1 || *r.Memory != 4 || *r.MemoryPeak != 16 || *r.PeakCurrent != 8 || *r.PeakPSS != 3 || r.PeakRSS != 10 {
		t.Fatalf("wrong units or merged gauges %+v", r)
	}
}

func TestRejectedTLS(t *testing.T) {
	verifiedServer(t, false)
	for _, name := range []string{"wrong name", "wrong ALPN"} {
		t.Run(name, func(t *testing.T) {
			if name == "wrong name" {
				setFlag(t, host, "wrong.invalid")
			} else {
				setFlag(t, proto, "h2")
			}
			client, err := newClient()
			if err != nil {
				t.Fatal(err)
			}
			defer client.CloseIdleConnections()
			if res, err := client.Get(*endpoint); err == nil {
				res.Body.Close()
				t.Fatal("unexpected TLS success")
			}
		})
	}
	invalid := filepath.Join(t.TempDir(), "invalid.pem")
	if err := os.WriteFile(invalid, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	setFlag(t, ca, invalid)
	if _, err := newClient(); err == nil {
		t.Fatal("CA file accepted")
	}
}

func TestResourceStopsAndPreservation(t *testing.T) {
	setFlag(t, endpoint, "http://127.0.0.1:1/")
	setFlag(t, digest, fmt.Sprintf("%x", sha256.Sum256([]byte("ok"))))
	setFlag(t, rate, int64(1))
	setFlag(t, interval, time.Second)
	path := filepath.Join(t.TempDir(), "existing.jsonl")
	setFlag(t, intervals, path)
	if err := os.WriteFile(path, []byte("sentinel"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := execute(); !os.IsExist(err) {
		t.Fatal("output was not protected", err)
	}
	if saved, err := os.ReadFile(path); err != nil || string(saved) != "sentinel" {
		t.Fatal("overwrote existing result")
	}
	if _, err := processSample(os.Getpid(), 1); err == nil {
		t.Fatal("ignored server RSS")
	}
	if _, err := processSample(1<<30, 1<<30); err == nil {
		t.Fatal("ignored missing process")
	}
	setFlag(t, maxClientRSS, int64(1))
	if _, err := sampleUsage(); err == nil {
		t.Fatal("ignored load generator RSS")
	}
}

func TestTimeoutAndMisses(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		<-r.Context().Done()
	}))
	defer s.Close()
	setFlag(t, endpoint, s.URL)
	setFlag(t, rate, int64(100))
	setFlag(t, concurrency, 1)
	setFlag(t, timeout, 80*time.Millisecond)
	client, err := newClient()
	if err != nil {
		t.Fatal(err)
	}
	defer client.CloseIdleConnections()
	out, err := run(client, sha256.Sum256(nil), 200*time.Millisecond, nil)
	if err != nil {
		t.Fatal(err)
	}
	if out.Timeouts == 0 || out.Timeouts != out.Errors || out.OK != 0 || out.Missed == 0 || out.Missed+out.Errors != 20 {
		t.Fatalf("timeout accounting %+v", out)
	}
}

func TestFailedIntervalPersists(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, "wrong")
	}))
	defer s.Close()
	setFlag(t, endpoint, s.URL)
	setFlag(t, interval, time.Second)
	setFlag(t, intervals, "sample.jsonl")
	setFlag(t, rate, int64(3))
	setFlag(t, concurrency, 1)
	client, err := newClient()
	if err != nil {
		t.Fatal(err)
	}
	defer client.CloseIdleConnections()
	var lines bytes.Buffer
	_, err = run(client, sha256.Sum256([]byte("ok")), 3*time.Second, json.NewEncoder(&lines))
	if err == nil {
		t.Fatal("did not stop after failed interval")
	}
	var first intervalRow
	if err := json.Unmarshal(lines.Bytes(), &first); err != nil || first.OK != 0 || first.Errors != 3 || first.Index != 0 {
		t.Fatalf("failed interval was not retained %+v %v", first, err)
	}
}

func TestLateResponsesFollowDueTime(t *testing.T) {
	var first sync.Once
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		first.Do(func() { time.Sleep(1200 * time.Millisecond) })
		io.WriteString(w, "ok")
	}))
	defer s.Close()
	setFlag(t, endpoint, s.URL)
	setFlag(t, interval, time.Second)
	setFlag(t, intervals, "sample.jsonl")
	setFlag(t, duration, 2*time.Second)
	setFlag(t, rate, int64(4))
	setFlag(t, concurrency, 1)
	client, err := newClient()
	if err != nil {
		t.Fatal(err)
	}
	defer client.CloseIdleConnections()
	var lines bytes.Buffer
	out, err := run(client, sha256.Sum256([]byte("ok")), *duration, json.NewEncoder(&lines))
	if err != nil || out.OK != 8 {
		t.Fatalf("unexpected run %+v %v", out, err)
	}
	var row intervalRow
	if err := json.NewDecoder(&lines).Decode(&row); err != nil {
		t.Fatal(err)
	}
	if row.Index != 0 || row.OK != 4 || row.P99 < 1200 || row.LaunchP99 < 900 || row.ServiceP99 < 1200 || row.Missed != 0 {
		t.Fatalf("late interval %+v", row)
	}
}
