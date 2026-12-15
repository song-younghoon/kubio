package main

import (
	"bytes"
	"io"
	"net/http"
	"testing"
)

func TestMediumValidation(t *testing.T) {
	old := reference
	defer func() { reference = old }()
	reference = bytes.Repeat(old, 64)
	data := bytes.Clone(reference)
	data[50000] ^= 1
	for i, body := range [][]byte{reference, data, reference[:len(reference)-1], append(bytes.Clone(reference), 0)} {
		r := &http.Response{Proto: "HTTP/1.1", StatusCode: 200, Header: http.Header{"Content-Type": {mime}}, ContentLength: -1, Body: io.NopCloser(bytes.NewReader(body))}
		if ok, _ := verified(r, "", make([]byte, len(reference)+1)); ok != (i == 0) {
			t.Fatal(i)
		}
	}
}
