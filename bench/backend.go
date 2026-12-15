// Deterministic loopback-only origin. OS-assigned port by default.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"sync"
	"time"
)

type stats struct {
	Calls       uint64 `json:"calls"`
	Connections uint64 `json:"connections"`
	H1          uint64 `json:"h1"`
	Method      string `json:"method"`
	URI         string `json:"uri"`
}

type seenKey struct{}

func main() {
	port := flag.Int("port", 0, "loopback port")
	flag.Parse()
	if *port != 0 && *port < 1024 {
		panic("use an unprivileged port")
	}
	listener, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", *port))
	if err != nil {
		panic(err)
	}
	small := bytes.Repeat([]byte("0123456789abcdef"), 64)
	large := bytes.Repeat(small, 1024)
	smallLen, largeLen := strconv.Itoa(len(small)), strconv.Itoa(len(large))
	var mu sync.Mutex
	var observed stats
	server := &http.Server{
		ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second,
		// Count each HTTP/1 connection only on its first data request. The
		// controller can take snapshots without affecting reuse statistics.
		ConnContext: func(ctx context.Context, _ net.Conn) context.Context {
			return context.WithValue(ctx, seenKey{}, new(bool))
		},
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == "GET" && r.URL.Path == "/__stats" {
				mu.Lock()
				snapshot := observed
				mu.Unlock()
				w.Header().Set("Content-Type", "application/json")
				json.NewEncoder(w).Encode(snapshot)
				return
			}
			seen := r.Context().Value(seenKey{}).(*bool)
			mu.Lock()
			observed.Calls++
			if !*seen {
				*seen = true
				observed.Connections++
			}
			if r.Proto == "HTTP/1.1" {
				observed.H1++
			}
			observed.Method, observed.URI = r.Method, r.RequestURI
			mu.Unlock()

			data := small
			length := smallLen
			switch r.URL.Path {
			case "/healthz":
				data = []byte("ok")
				length = "2"
			case "/api/big":
				data = large
				length = largeLen
			case "/api/echo":
				body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
				if err != nil {
					http.Error(w, "too large", 413)
					return
				}
				data = append([]byte(r.URL.RequestURI()+" "), body...)
				length = strconv.Itoa(len(data))
			}
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.Header().Set("Content-Length", length)
			w.Write(data)
		}),
	}
	fmt.Println(listener.Addr())
	if err = server.Serve(listener); err != nil {
		panic(err)
	}
}
