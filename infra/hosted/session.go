package main

import (
	"crypto/rand"
	_ "embed"
	"html/template"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

//go:embed portal.html
var portalHTML string

var portal = template.Must(template.New("portal").Parse(portalHTML))

const cookieName = "__Host-gateway"
const lifetime = 12 * time.Hour

type sessions struct {
	mu      sync.Mutex
	expires map[string]time.Time
}

func (s *sessions) valid(id string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return time.Now().Before(s.expires[id])
}

func (s *sessions) change(w http.ResponseWriter, old string, login bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.expires, old)
	cookie := &http.Cookie{Name: cookieName, Path: "/", Secure: true, HttpOnly: true,
		SameSite: http.SameSiteLaxMode, MaxAge: -1}
	if login {
		now := time.Now()
		for id, until := range s.expires {
			if !until.After(now) {
				delete(s.expires, id)
			}
		}
		cookie.Value = rand.Text()
		cookie.MaxAge = int(lifetime.Seconds())
		s.expires[cookie.Value] = now.Add(lifetime)
	}
	http.SetCookie(w, cookie)
}

func destination(next string) string {
	u, err := url.Parse(next)
	if err == nil && !u.IsAbs() && u.Host == "" && !strings.Contains(u.Path, "\\") {
		for _, prefix := range []string{"/d/", "/prometheus/", "/jaeger/", "/alerts/"} {
			if strings.HasPrefix(u.Path, prefix) {
				return u.RequestURI()
			}
		}
	}
	return "/"
}

func page(w http.ResponseWriter, status int, signedIn bool, next, username, message string) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.WriteHeader(status)
	portal.Execute(w, struct {
		SignedIn              bool
		Next, Username, Error string
	}{signedIn, next, username, message})
}

func browserHandler(ui http.Handler) http.Handler {
	store := sessions{expires: make(map[string]time.Time)}
	return http.NewCrossOriginProtection().Handler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "private, no-store")
		var id string
		if cookie, err := r.Cookie(cookieName); err == nil {
			id = cookie.Value
		}
		signedIn := store.valid(id)
		read := r.Method == "GET" || r.Method == "HEAD"
		switch r.URL.Path {
		case "/login", "/login/":
			if read {
				next := destination(r.URL.Query().Get("next"))
				if signedIn {
					http.Redirect(w, r, next, 303)
					return
				}
				page(w, 200, false, next, "", "")
				return
			}
			if r.Method != "POST" {
				http.Error(w, "Method not allowed", 405)
				return
			}
			r.Body = http.MaxBytesReader(w, r.Body, 4096)
			if r.ParseForm() != nil {
				http.Error(w, "Please reload and try again.", 400)
				return
			}
			next := destination(r.PostForm.Get("next"))
			user := strings.TrimSpace(r.PostForm.Get("username"))
			if !equal(r.PostForm.Get("password"), keys.Password) || !equal(user, keys.Username) {
				page(w, 401, false, next, user, "Incorrect username or password. Please try again.")
				return
			}
			store.change(w, id, true)
			http.Redirect(w, r, next, 303)
			return
		case "/logout":
			if r.Method == "POST" || (read && r.Header.Get("Sec-Fetch-Site") == "same-origin") {
				store.change(w, id, false)
			}
			http.Redirect(w, r, "/login", 303)
			return
		}
		if !signedIn {
			if read && (r.URL.Path == "/" || r.Header.Get("Sec-Fetch-Mode") == "navigate" || destination(r.URL.Path) != "/") {
				login := "/login"
				if next := destination(r.URL.RequestURI()); next != "/" {
					login += "?next=" + url.QueryEscape(next)
				}
				http.Redirect(w, r, login, 303)
			} else {
				http.Error(w, "Sign in required", 401)
			}
			return
		}
		if r.URL.Path == "/" && read {
			page(w, 200, true, "", keys.Username, "")
			return
		}
		ui.ServeHTTP(w, r)
	}))
}
