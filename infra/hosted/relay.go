// One HTTPS origin for four loopback-only UIs. A separate, write-only
// credential lets the gateway report telemetry after each chat request.
package main

import (
    "crypto/subtle"
    "encoding/json"
    "io"
    "log"
    "net/http"
    "net/http/httputil"
    "net/url"
    "os"
    "strings"
    "sync"
    "time"
)

type secrets struct {
    Username, Password, Token string
}

type snapshot struct {
    updated time.Time
    data []byte
}

var (
    keys secrets
    lock sync.Mutex
    workers = map[string]snapshot{}
)

func equal(a, b string) bool {
    return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}

func proxy(port string) http.Handler {
    target, _ := url.Parse("http://127.0.0.1:" + port)
    return &httputil.ReverseProxy{Rewrite: func(p *httputil.ProxyRequest) {
        p.SetURL(target)
        p.Out.Host = p.In.Host
        p.Out.Header.Del("Authorization")
        p.Out.Header.Del("X-Webauth-User")
        p.Out.Header.Set("X-Forwarded-Proto", "https")
    }}
}

func metrics(w http.ResponseWriter, r *http.Request) {
    w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
    lock.Lock()
    defer lock.Unlock()
    for id, sample := range workers {
        if time.Since(sample.updated) > time.Hour {
            delete(workers, id)
        } else {
            w.Write(sample.data)
        }
    }
}

func receive(w http.ResponseWriter, r *http.Request) {
    id := r.Header.Get("X-Worker")
    data, err := io.ReadAll(r.Body)
    if err != nil || len(id) != 16 || len(data) == 0 {
        http.Error(w, "invalid snapshot", 400)
        return
    }
    lock.Lock()
    defer lock.Unlock()
    if _, ok := workers[id]; !ok && len(workers) >= 64 {
        var oldest string
        for k, v := range workers {
            if oldest == "" || v.updated.Before(workers[oldest].updated) {
                oldest = k
            }
        }
        delete(workers, oldest)
    }
    workers[id] = snapshot{time.Now(), data}
    w.WriteHeader(204)
}

func ready(w http.ResponseWriter, r *http.Request) {
    c := http.Client{Timeout: 2*time.Second}
    for _, addr := range []string{"3000/api/health", "9090/prometheus/-/ready",
        "9093/alerts/-/ready", "16686/jaeger/api/services"} {
        resp, err := c.Get("http://127.0.0.1:" + addr)
        if err != nil {
            http.Error(w, "starting", 503)
            return
        }
        resp.Body.Close()
        if resp.StatusCode != 200 {
            http.Error(w, "unavailable", 503)
            return
        }
    }
    w.WriteHeader(200)
}

func main() {
    data, err := os.ReadFile("/etc/secrets/monitor.json")
    if err != nil || json.Unmarshal(data, &keys) != nil || keys.Username == "" ||
        len(keys.Password) < 20 || len(keys.Token) < 32 || keys.Token == keys.Password {
        log.Fatal("missing or invalid monitoring credentials")
    }
    go func() {
        log.Fatal(http.ListenAndServe("127.0.0.1:9101", http.HandlerFunc(metrics)))
    }()
    ui := http.NewServeMux()
    ui.Handle("/prometheus/", proxy("9090"))
    ui.Handle("/alerts/", proxy("9093"))
    ui.Handle("/jaeger/", proxy("16686"))
    ui.Handle("/", proxy("3000"))
    traces := proxy("4318")
    handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
        w.Header().Set("Cache-Control", "private, no-store")
        w.Header().Set("X-Content-Type-Options", "nosniff")
        if r.URL.Path == "/ready" && r.Method == "GET" {
            ready(w, r)
            return
        }
        if r.URL.Path == "/v1/traces" || r.URL.Path == "/snapshot" {
            if r.Method != "POST" || !equal(r.Header.Get("Authorization"), "Bearer "+keys.Token) {
                http.Error(w, "forbidden", 403)
                return
            }
            r.Body = http.MaxBytesReader(w, r.Body, 512*1024)
            if r.URL.Path == "/snapshot" {
                receive(w, r)
            } else {
                traces.ServeHTTP(w, r)
            }
            return
        }
        name, pass, ok := r.BasicAuth()
        if !ok || !equal(name, keys.Username) || !equal(pass, keys.Password) {
            w.Header().Set("WWW-Authenticate", `Basic realm="LLM Gateway monitoring"`)
            http.Error(w, "sign in required", 401)
            return
        }
        if r.Method != "GET" && r.Method != "HEAD" {
            if origin := r.Header.Get("Origin"); origin != "" && origin != "https://"+r.Host &&
                !(strings.HasPrefix(r.Host, "localhost:") && origin == "http://"+r.Host) {
                http.Error(w, "invalid origin", 403)
                return
            }
        }
        ui.ServeHTTP(w,r)
    })
    server := &http.Server{Addr: ":"+os.Getenv("PORT"), Handler: handler,
        ReadHeaderTimeout: 10*time.Second, ReadTimeout: 30*time.Second, IdleTimeout: 60*time.Second}
    log.Fatal(server.ListenAndServe())
}
