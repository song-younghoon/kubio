package main

import (
	"context"
	"net/http"
	"runtime"
	"testing"
	"time"
)

func TestM20Windows(t *testing.T) {
	for _, lengths := range [][2]time.Duration{
		{400 * time.Millisecond, 700 * time.Millisecond},
		{time.Second, 2 * time.Second},
		{2 * time.Second, 8 * time.Second},
	} {
		w, d := lengths[0], lengths[1]
		c, err := configure("8000,8000", "", 0, 32, 12000, w, d)
		if err != nil {
			t.Fatal(err)
		}
		p := phase{duration: d, count: d.Nanoseconds() * c.rate / 1e9}
		drain := time.Millisecond
		r := p.report(c, nil, d+drain, "result")
		if r["drain_ns"] != drain.Nanoseconds() || r["duration_ns"] != d.Nanoseconds() ||
			r["gomaxprocs"] != runtime.GOMAXPROCS(0) || r["missed"] != p.count ||
			r["ok"] != int64(0) || r["rps"] != float64(0) {
			t.Fatal(r)
		}
	}
	if _, err := configure("8000,8000", "", 0, 32, 0, 2*time.Second, 8*time.Second+1); err == nil {
		t.Fatal("unexpected duration accepted")
	}
}

func TestM20Accounting(t *testing.T) {
	var a, b, all stats
	a.account(true, true, nil, nil)
	a.total.add(time.Millisecond)
	a.launch.add(0)
	a.service.add(time.Millisecond)
	a.account(false, false, &http.Response{StatusCode: 503}, nil)
	b.account(false, true, nil, context.DeadlineExceeded)
	b.account(false, false, &http.Response{StatusCode: 200}, nil)
	all.merge(&a)
	all.merge(&b)
	r := all.report(6, time.Second)
	for k, expected := range map[string]int64{
		"planned": 6, "started": 4, "ok": 1, "errors": 3, "missed": 2,
		"timeouts": 1, "bad_status": 1, "invalid_response": 1, "transport_errors": 1,
		"after_window_ok": 1, "after_window_errors": 1,
	} {
		if r[k] != expected {
			t.Fatal(k, r[k])
		}
	}
}
