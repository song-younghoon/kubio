package main

import (
	"testing"
	"time"
)

func TestM13PlaintextConcurrency(t *testing.T) {
	for _, total := range []int{32, 128} {
		c, err := configure("8100,8100", "", 0, total, 0, time.Second, 5*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		lanes := [2]int{}
		sockets := c.sockets()
		for _, s := range sockets {
			lanes[s.lane]++
			if s.port != 8100 || s.concurrency != 1 || s.local.Load() != 0 {
				t.Fatalf("unexpected endpoint, concurrency or source binding %+v", s)
			}
		}
		if len(sockets) != total || lanes != [2]int{total / 2, total / 2} {
			t.Fatal("wrong group size", total, lanes)
		}
	}
}

func TestM13LoadConstraints(t *testing.T) {
	ca := testCA(t)
	for _, tc := range []struct {
		tls             string
		h2, concurrency int
		rate            int64
	}{
		{"", 0, 0, 0}, {"", 0, 64, 0}, {"", 0, 128, 12000}, {ca, 0, 128, 0},
		{ca, 1, 128, 0}, {ca, 4, 128, 0}, {ca, 2, 32, 0}, {ca, 4, 32, 12000},
		{ca, 1, 32, 12000}, {"", 1, 32, 0}, {"", 4, 32, 0},
	} {
		if _, err := configure("8100,8100", tc.tls, tc.h2, tc.concurrency, tc.rate, time.Second, 5*time.Second); err == nil {
			t.Fatal("accepted invalid condition", tc)
		}
	}
}
