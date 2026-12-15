package main

import (
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestAdmissionFailure(t *testing.T) {
	const msg = "upstream unavailable"
	for _, body := range []string{msg, "", msg + "!", "bogus"} {
		r := &http.Response{Proto: "HTTP/1.1", StatusCode: 503, Body: io.NopCloser(strings.NewReader(body)), ContentLength: int64(len(msg)), Header: http.Header{"Content-Type": {mime}}}
		if unavailable(r, make([]byte, 1025)) != (body == msg) {
			t.Fatal(body)
		}
	}
	var total stats
	total.merge(&stats{failed: 3, unavailable: 3})
	m := total.report(0, time.Second)
	if m["errors"] != int64(3) || m["http_503"] != m["errors"] || m["ok"] != int64(0) || m["started"] != int64(3) {
		t.Fatal(m)
	}
}
