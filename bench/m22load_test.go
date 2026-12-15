package main

import (
	"context"
	"testing"
	"time"
)

func TestLedgerWindow(t *testing.T) {
	p := &phase{start: time.Now(), duration: time.Second, count: 12000, ledger: make([]entry, 12000)}
	end := p.start.Add(p.duration)
	if inWindow(end, end) || !inWindow(end.Add(-1), end) {
		t.Fatal("exclusive launch deadline")
	}
	for i := 0; i < 12000; i++ {
		due, ok := p.ticket(12000, i%2)
		if !ok {
			t.Fatal("early miss")
		}
		// One never launched and one cancelled. Completions exactly on the boundary still count.
		if i != 0 {
			p.record(due, due, end, i != 1)
		}
	}
	if p.ledger[0] != (entry{}) || p.ledger[1].State != 2 || p.ledger[11999].T2 != 1e9 || p.ledger[11999].State != 1 {
		t.Fatal("miss, cancellation or final completion")
	}
	var w stats
	w.account(false, false, nil, context.Canceled)
	if w.failed != 1 || w.transportError != 1 || w.ok != 0 {
		t.Fatal("cancelled counted as success")
	}
	if n := testing.AllocsPerRun(100, func() { p.record(p.start, p.start, end, true) }); n != 0 {
		t.Fatalf("%f allocations", n)
	}
}
