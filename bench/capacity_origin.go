// Concurrent HTTP/1.1 origin for the isolated connection-capacity experiment.
// /api shares the target with /hold. Only the controller accesses /state and /release.
package main

import (
	"bytes"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

func main() {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	data := bytes.Repeat([]byte("0123456789abcdef"), 64)
	var held atomic.Int64
	released := make(chan struct{})
	var once sync.Once
	mux := http.NewServeMux()
	mux.HandleFunc("GET /state", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, held.Load())
	})
	mux.HandleFunc("POST /release", func(w http.ResponseWriter, _ *http.Request) {
		once.Do(func() { close(released) })
		w.WriteHeader(http.StatusNoContent)
	})
	respond := func(w http.ResponseWriter, body []byte) {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Content-Length", strconv.Itoa(len(body)))
		w.Write(body)
	}
	mux.HandleFunc("GET /api", func(w http.ResponseWriter, _ *http.Request) {
		respond(w, data)
	})
	mux.HandleFunc("GET /hold", func(w http.ResponseWriter, r *http.Request) {
		count := held.Add(1)
		defer held.Add(-1)
		if count > 10000 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		select {
		case <-r.Context().Done():
			return
		case <-released:
			w.Header().Set("Connection", "close")
			respond(w, []byte("ok"))
		case <-time.After(300 * time.Second):
			w.WriteHeader(http.StatusGatewayTimeout)
		}
	})
	server := http.Server{
		Handler: mux, ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 310 * time.Second,
		IdleTimeout: 30 * time.Second, WriteTimeout: 310 * time.Second, MaxHeaderBytes: 64 << 10,
	}
	fmt.Println(listener.Addr())
	panic(server.Serve(listener))
}
