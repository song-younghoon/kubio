// Deterministic loopback-only origin. OS-assigned port by default.
package main

import (
	"bytes"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"time"
)

func main() {
	port := flag.Int("port", 0, "loopback port")
	flag.Parse()
	listener, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", *port))
	if err != nil {
		panic(err)
	}
	small := bytes.Repeat([]byte("0123456789abcdef"), 64)
	large := bytes.Repeat(small, 1024)
	server := &http.Server{
		ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			data := small
			switch r.URL.Path {
			case "/healthz":
				data = []byte("ok")
			case "/api/big":
				data = large
			case "/api/echo":
				body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
				if err != nil {
					http.Error(w, "too large", 413)
					return
				}
				data = append([]byte(r.URL.RequestURI()+" "), body...)
			}
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.Header().Set("Content-Length", fmt.Sprint(len(data)))
			w.Write(data)
		}),
	}
	fmt.Println(listener.Addr())
	if err = server.Serve(listener); err != nil {
		panic(err)
	}
}
