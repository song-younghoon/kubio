package main

import (
	"bytes"
	"io"
	"net/http"
	"testing"
	"time"
)

func TestScreen(t *testing.T) {
	c, err := configure("8100,8100", "", 0, 48, 0, time.Second, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	count := [2]int{}
	for _, s := range c.sockets() {
		if s.concurrency != 1 || s.port != 8100 {
			t.Fatal("unexpected screen socket layout")
		}
		count[s.lane]++
	}
	if count != [2]int{24, 24} {
		t.Fatal(count)
	}
	if _, err := configure("8100,8100", "", 0, 48, 12000, time.Second, 2*time.Second); err == nil {
		t.Fatal("fixed load outside the M19 screening plan")
	}
	old := reference
	defer func() { reference = old }()
	reference = bytes.Repeat(old, 2)
	wrong := bytes.Clone(reference)
	wrong[2047] ^= 1
	for i, body := range [][]byte{reference, old, wrong, append(bytes.Clone(reference), 1)} {
		r := &http.Response{Proto: "HTTP/1.1", StatusCode: 200, Header: http.Header{"Content-Type": {mime}}, ContentLength: -1, Body: io.NopCloser(bytes.NewReader(body))}
		if ok, _ := verified(r, "", make([]byte, 2049)); ok != (i == 0) {
			t.Fatal(i)
		}
	}
}

func TestFollowWarmup(t *testing.T) {
	c, err := configure("8100,8100", "", 0, 32, 12000, 500*time.Millisecond, 2*time.Second)
	if err != nil || c.rate != 12000 {
		t.Fatal(c, err)
	}
}
